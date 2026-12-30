"""The board: server-rendered pages over the loops' folders, on this machine only.

Every request reads the files again; there is no cache and no database. Every request must name
this server as its host and, the static files and the entry excepted, carry the session cookie
that the address printed by `serve` sets (`board/access.py`). Requests that change anything (a
reply, a stop, a start) are forms that also carry the token of this server process.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import posixpath
import re
import secrets
import signal
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, cast
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup

from loopcaptain.agents import agents, checkout_of
from loopcaptain.board.access import COOKIE_NAME, ENTER_PATH, HOST, Session, is_open, local_path
from loopcaptain.board.answer import IDLE_SESSION, MAX_REPLY_CHARS, STOPPABLE, send_reply, send_stop
from loopcaptain.board.command import files_mark, named_files, read_command
from loopcaptain.board.copies import Heard, heard_of
from loopcaptain.board.discover import (
    Config,
    LoopView,
    Repo,
    find_loop,
    find_repo,
    find_repos,
    git_branch,
    load_config,
    load_loop,
    loops_of,
    named_machines,
    own_config,
    put_aside,
    reason,
    unreadable_folders,
    untrusted_there,
)
from loopcaptain.board.errors import add_error_pages, secured
from loopcaptain.board.files import TEXT_SUFFIXES, inside, is_named, named_paths, read_bounded
from loopcaptain.board.filters import ago, lead, minutes, place, stamp, tokens, usd
from loopcaptain.board.graph import layout
from loopcaptain.board.notify import Notifier, read_settings
from loopcaptain.board.overview import (
    APART,
    GROUPS,
    filter_views,
    group_of,
    projects_of,
    repeated_on_a_machine,
    toward,
)
from loopcaptain.board.steer import Runner, ask_there, views_as_shown, views_to_tell, waiting_there
from loopcaptain.board.trend import CHART_ROUNDS, caps_of, charts_of, figure, trail_of
from loopcaptain.prompts import prompts
from loopcaptain.protocol import spec_text, store
from loopcaptain.protocol.models import EVENTS_FILE, INBOX_FILE, MANIFEST_FILE, FindingRef, Manifest, now
from loopcaptain.protocol.signing import board_keys, earlier_marks, is_from_board, read_board_keys
from loopcaptain.protocol.state import STATUS_TEXT, LoopState, RoundState, no_progress_signs
from loopcaptain.protocol.store import StoreError
from loopcaptain.protocol.validate import validate_loop

log = logging.getLogger("loopcaptain.web")

HERE = Path(__file__).parent
#: A host name the person adds, such as the one `tailscale serve` gives: letters, digits, hyphens, dots.
HOST_NAME = re.compile(
    r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*"
)
#: The parts of a loop's page, each with its own address: ?tab=<name>.
#: How the person can settle a finding from the board, as the reply reads them. `fixed` and
#: `duplicate` are the loop's to say: only its own run shows them.
SETTLE_WORDS = {"accepted": "Accept as is", "wontfix": "Won't fix", "false_positive": "Not a problem"}
#: How long the header's figures may be reused while no loop's files change: statuses also move
#: with the clock (a silent round turns stalled), so not for longer.
TOTALS_FRESH_S = 5
#: The project's documentation site: the protocol, the guides and every command, explained at length.
DOCS_URL = "https://faviens.github.io/loopcaptain/"
TABS = ("overview", "rounds", "findings", "items", "inbox")
#: The two parts of the first page: every loop under its project, and what waits for the person.
OVERVIEW_TABS = ("loops", "waiting")
#: How many rounds the round grid draws at once, and how many rows a table of findings or
#: messages: a loop of thousands of rounds is still one page a browser can hold.
GRID_ROUNDS = 30
ROWS_SHOWN = 300
#: A status change further ahead than this is left to a later page load.
TURN_HORIZON = timedelta(days=7)
#: The statuses in which a pause can be taken: a paused loop is offered Resume instead, and an
#: idle one only while it shows life (`can_pause`).
PAUSABLE = STOPPABLE - {"paused", "idle"}
#: The statuses in which a loop is under way, stands still for a pause or has said when it is back.
#: How long the Run card shows what a machine said to the last Start or End.
LAST_SAID_KEPT = timedelta(days=1)
STARTED_ELSEWHERE = frozenset({"running", "sleeping", "paused"})
#: What a line of the inbox says where it carries no text, by its kind.
SAID_WITHOUT_TEXT = {
    "reply": "",
    "stop": "Stop after the current round.",
    "pause": "Stand still until Resume.",
    "resume": "Go on.",
}
#: Overview order: what needs the person first, then what moves, then the rest.
STATUS_ORDER = (
    "waiting",
    "failed",
    "stalled",
    "running",
    "sleeping",
    "paused",
    "capped",
    "idle",
    "stopped",
    "new",
    "done",
)

NextHandler = Callable[[Request], Awaitable[Response]]
STALE_FORM_TEXT = (
    "Nothing was sent: that page was drawn before the board last started. This one is fresh; send again."
)


#: What the first page's address says for "the loops of this machine": no machine has this name.
THIS_MACHINE = "."


class StaleForm(Exception):
    """A form that carries another server process's token, or none that this one made."""

    def __init__(self, repo_key: str, loop_id: str) -> None:
        super().__init__("a form from an older page")
        self.repo_key = repo_key
        self.loop_id = loop_id


MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")


def can_pause(state: LoopState) -> bool:
    """Whether a pause sent now would be taken where it is meant.

    An idle loop that shows life may be at work: an agent session its Stop hook reports writes its
    lines when a turn ends, and a loop may sleep between rounds without saying so. An idle loop
    that is silent runs nothing: a pause would wait unread and hold its next start at once."""
    return state.status in PAUSABLE or (state.status == "idle" and state.shows_life)


def asset_stamp() -> str:
    """A short digest of the stylesheet and the script: in their address, so a browser never keeps
    an old copy once either changes."""
    digest = hashlib.sha256()
    for name in ("style.css", "board.js"):
        digest.update((HERE / "static" / name).read_bytes())
    return digest.hexdigest()[:10]


def board_words() -> str:
    """The line under the board's name: what this board shows."""
    try:
        named = named_machines()
    except StoreError:  # a config that cannot be read is said on the page, not here
        named = ()
    return "the agent loops on your machines" if named else "the agent loops on this machine"


def make_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters.update(
        ago=ago, usd=usd, minutes=minutes, tokens=tokens, stamp=stamp, place=place, figure=figure, lead=lead
    )
    templates.env.globals["status_text"] = STATUS_TEXT
    templates.env.globals["docs_url"] = DOCS_URL
    templates.env.globals["board_words"] = board_words
    templates.env.globals["settle_words"] = SETTLE_WORDS
    templates.env.globals["asset_stamp"] = asset_stamp
    templates.env.globals["stoppable"] = STOPPABLE
    templates.env.globals["can_pause"] = can_pause
    templates.env.globals["said_without_text"] = SAID_WITHOUT_TEXT
    templates.env.globals["group_of"] = group_of
    templates.env.globals["no_progress"] = no_progress_signs
    templates.env.globals["trail_of"] = trail_of
    templates.env.globals["toward"] = toward
    return templates


def create_app(
    config: Callable[[], Config] = load_config,
    runner: Runner | None = None,
    *,
    allowed_hosts: frozenset[str],
    session: Session | None = None,
    named_sessions: Mapping[str, Session] | None = None,
) -> FastAPI:
    """The board. `allowed_hosts` is required: a board that answers to any host name can be reached
    by a web page that points its own name at this machine. `session` holds the key of the address
    that lets a browser in; without one the app makes its own and keeps it in `app.state.session`.
    `named_sessions` gives a host name a session of its own (`app.state.named_sessions`): a request
    that names such a host is let in by that session's key and cookie and by no other."""
    app = FastAPI(title="Loopcaptain", docs_url=None, redoc_url=None, openapi_url=None)
    templates = make_templates()
    steer = runner or Runner()
    token = secrets.token_urlsafe(24)
    app.state.token = token
    door = session or Session()
    app.state.session = door
    doors = dict(named_sessions or {})
    app.state.named_sessions = doors

    def door_of(request: Request) -> Session:
        """The session of the host a request names: a named host's own, else the board's."""
        return doors.get(request.headers.get("host", ""), door)

    def named_host(request: Request) -> dict[str, str]:
        """For every page: the named host a request came in under, or nothing on the board's own address."""
        host = request.headers.get("host", "")
        return {"named": host if host in doors else ""}

    templates.context_processors.append(named_host)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    add_error_pages(app, templates)

    @app.middleware("http")
    async def only_this_host(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        host = request.headers.get("host", "")
        if host not in allowed_hosts:
            return PlainTextResponse("this board answers only on its own address", status_code=400)
        if host in doors:
            # A named host is reached through a proxy that serves HTTPS and speaks plain HTTP to the
            # board. Not every proxy says so in a header, so the addresses on a page never depend on it.
            request.scope["scheme"] = "https"
        if is_open(request.url.path) or door_of(request).admits(request.cookies):
            response = await call_next(request)
        else:
            response = locked(request)
        return secured(response)

    def locked(request: Request, spent: bool = False) -> Response:
        """What a browser without the cookie gets, whatever it asked for: where to find the address,
        or, for an address used already, how to get a new one."""
        return templates.TemplateResponse(request, "locked.html", {"spent": spent}, status_code=401)

    @app.get(ENTER_PATH, name="enter")
    def enter(request: Request, key: str = "", next: str = "/") -> Response:
        here = door_of(request)
        if here.admits(request.cookies):
            return RedirectResponse(local_path(next), status_code=303)
        if not here.opens(key):
            return locked(request)
        cookie = here.issue()
        if cookie is None:
            return locked(request, spent=True)
        response = RedirectResponse(local_path(next), status_code=303)
        response.set_cookie(
            here.cookie_name, cookie, httponly=True, samesite="strict", path="/", secure=here.secure
        )
        return response

    def problems_of(repo: Repo, loop_id: str) -> list[str]:
        """What is wrong with a loop the board lists but cannot load, in the words of `validate`."""
        try:
            return validate_loop(repo.path, loop_id).problems or ["loop.json cannot be read"]
        except Exception as error:
            return [f"loop.json cannot be read: {reason(error)}"]

    def check_token(given: str, repo_key: str, loop_id: str) -> None:
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise StaleForm(repo_key, loop_id)

    @app.exception_handler(StaleForm)
    def stale_form(request: Request, problem: StaleForm) -> Response:
        """A form from a page drawn before this board started: nothing is done, the loop's page says so."""
        return back(problem.repo_key, problem.loop_id, error=STALE_FORM_TEXT)

    def view_of(repo_key: str, loop_id: str) -> tuple[Repo, Manifest, LoopView]:
        found = find_loop(config(), repo_key, loop_id)
        if found is None:
            raise HTTPException(404, "no such loop on this board")
        repo, manifest = found
        process = steer.process(repo, loop_id)
        return repo, manifest, load_loop(repo, loop_id, process_alive=bool(process and process.alive))

    def all_views() -> list[LoopView]:
        return views_as_shown(config(), steer)

    def same_id_elsewhere(repo_key: str, loop_id: str) -> tuple[str, ...]:
        """The other watched repositories that have a loop with this id, by their keys."""
        found = (
            (repo.machine, repo.key, name)
            for repo in find_repos(config())
            for name in store.loop_ids(repo.path)
        )
        return tuple(key for key in repeated_on_a_machine(found).get(loop_id, ()) if key != repo_key)

    #: The views the header last counted, and the file stats and second they were read at: every
    #: page shows the board's figures, and a page that reloads itself must not re-read every loop.
    counted: dict[str, object] = {}

    def totals() -> dict[str, object] | None:
        """The board's figures for the header of every page; None where the loops cannot be read."""
        try:
            stamp = (overview_fingerprint(), int(time.monotonic() // TOTALS_FRESH_S))
            if counted.get("stamp") != stamp:
                counted.update(stamp=stamp, views=all_views())
            views = [view for view in cast(list[LoopView], counted["views"]) if not view.hidden]
        except Exception:  # the header must never take a page down, an error page least of all
            log.exception("the header's figures could not be read")
            return None
        states = [view.state for view in views if view.state]
        return {
            "loops": len(views),
            "projects": len({view.repo.key for view in views}),
            "waiting": sum(1 for state in states if state.question),
            "running": sum(1 for view in views if group_of(view) == "running"),
            "troubled": sum(1 for view in views if group_of(view) == "look"),
            "usd": sum(state.cost_usd for state in states),
        }

    templates.env.globals["totals"] = totals

    def waiting_now() -> int:
        """How many loops wait for the person: a tab in the background shows it in its title and
        says so in a notification, without drawing the page again."""
        figures = totals()
        return int(cast(int, figures["waiting"])) if figures else 0

    def overview_fingerprint() -> str:
        """From file stats alone, in discovery order: the overview polls it every few seconds. Which
        loops are hidden is part of it: `hide` changes the page and no loop's file."""
        cfg = config()
        states = [
            store.fingerprint(home.path, loop_id)
            for repo in find_repos(cfg)
            for home, loop_id in loops_of(repo)
        ]
        hidden = hashlib.sha256("\0".join(sorted(str(entry) for entry in cfg.hidden)).encode()).hexdigest()[
            :8
        ]
        # A machine that goes quiet changes no file: its turn from heard to quiet is part of it.
        quiet = ",".join(f"{name}:{heard.error}" for name, heard in quiet_machines(cfg))
        return "|".join([*states, hidden, *([quiet] if cfg.machines else [])])

    def seal(note: str, error: str) -> str:
        """A mark only this server process can make, so a crafted link cannot put words on a page."""
        return hmac.new(token.encode(), f"{note}\0{error}".encode(), "sha256").hexdigest()

    def back(
        repo_key: str, loop_id: str, note: str = "", error: str = "", *, tab: str = "", back_to: str = ""
    ) -> RedirectResponse:
        """To the loop's page, on the tab the form was drawn on, with a message only this server can seal.

        `back_to` names the one other place a form may lead: the overview's waiting tab. It is a name,
        never an address, so a form cannot send the browser anywhere the board does not know."""
        url = str(app.url_path_for("loop_page", repo_key=repo_key, loop_id=loop_id))
        pairs = [("tab", tab)] if tab in TABS and tab != "overview" else []
        if back_to == "waiting":
            url, pairs = str(app.url_path_for("overview")), [("tab", "waiting")]
        if note or error:
            pairs += [("note", note), ("error", error), ("seal", seal(note, error))]
        query = "&".join(f"{key}={quote(value)}" for key, value in pairs if value)
        return RedirectResponse(f"{url}?{query}" if query else url, status_code=303)

    def message_of(request: Request) -> tuple[str, str]:
        note = request.query_params.get("note", "")
        error = request.query_params.get("error", "")
        given = request.query_params.get("seal", "")
        return (note, error) if hmac.compare_digest(given.encode(), seal(note, error).encode()) else ("", "")

    @app.get("/", response_class=HTMLResponse, name="overview")
    def overview(
        request: Request,
        tab: str = "",
        q: str = "",
        status: Annotated[list[str] | None, Query()] = None,
        finished: str = "",
        show: str = "",
        machine: str = "",
    ) -> Response:
        try:
            cfg = config()
            views = all_views()
            unreadable = unreadable_folders(cfg)
            error = ""
        except StoreError as problem:
            cfg, views, unreadable, error = Config(), [], [], str(problem)

        def rank(view: LoopView) -> tuple[int, float]:
            status = view.state.status if view.state else "failed"
            last = view.state.last_event if view.state else None
            return STATUS_ORDER.index(status), -(last.timestamp() if last else 0.0)

        note, told = message_of(request)
        views.sort(key=rank)
        # A figure asks for more than one status as the status given twice, the menu as one value
        # joined by commas, so Filter keeps them; an unknown one is dropped.
        asked = {part for value in status or () for part in value.split(",")}
        statuses = frozenset(asked) & frozenset(STATUS_ORDER)
        # One machine's loops, or this machine's: the table is narrowed, the figures count them all.
        picked = machine if machine in (THIS_MACHINE, *cfg.machines) else ""
        listed = [view for view in views if not picked or (view.repo.machine or THIS_MACHINE) == picked]
        shown, hidden = filter_views(listed, q, statuses, show_finished=finished == "1")
        found, _ = filter_views(listed, q, frozenset(), show_finished=True)
        groups: Counter[str] = Counter(group_of(view) for view in found)
        group = show if show in GROUPS else ""
        if group:  # one group, finished or not, whatever else the address says
            shown, hidden = [view for view in found if group_of(view) == group], 0
        else:
            shown = [view for view in shown if group_of(view) not in APART]
        seen = [view for view in views if not view.hidden]  # what the figures and the waiting tab count
        context = {
            "views": views,
            "projects": projects_of(shown),
            "project_count": len({view.repo.key for view in seen}),
            "hidden": hidden,
            "groups": GROUPS,
            "group_counts": groups,
            "filters": {
                "q": q,
                "statuses": statuses,
                "together": [name for name in STATUS_ORDER if name in statuses] if len(statuses) > 1 else [],
                "finished": finished == "1",
                "group": group,
                "machine": picked,
            },
            "this_machine": THIS_MACHINE,
            "quiet": quiet_machines(cfg),
            "statuses": STATUS_ORDER,
            "prompts": prompts(),
            "tab": tab if tab in OVERVIEW_TABS else "loops",
            "waiting": [view for view in seen if view.state and view.state.question],
            "waiting_projects": projects_of([view for view in seen if view.state and view.state.question]),
            "config": cfg,
            "error": error or told,
            "note": note,
            "unreadable": unreadable,
            "repeated": repeated_on_a_machine(
                (view.repo.machine, view.repo.key, view.loop_id) for view in views
            ),
            "token": token,
            "pulse": overview_fingerprint() if not error else "error",
            "turn_at": turn_at(views),
            "total_usd": sum(view.state.cost_usd for view in seen if view.state),
        }
        return templates.TemplateResponse(request, "overview.html", context)

    @app.get("/pulse", name="overview_pulse")
    def overview_pulse() -> JSONResponse:
        try:
            return JSONResponse({"pulse": overview_fingerprint(), "waiting": waiting_now()})
        except StoreError:
            return JSONResponse({"pulse": "error"})

    @app.get("/loop/{repo_key}/{loop_id}", response_class=HTMLResponse, name="loop_page")
    def loop_page(
        request: Request, repo_key: str, loop_id: str, tab: str = "", round: int | None = None
    ) -> Response:
        found = find_loop(config(), repo_key, loop_id)
        broken = find_repo(config(), repo_key, loop_id) if found is None else None
        if broken is not None:
            # Listed, but its loop.json cannot be read: say what is wrong instead of a bare error.
            context = {"repo": broken, "loop_id": loop_id, "problems": problems_of(broken, loop_id)}
            return templates.TemplateResponse(request, "unreadable.html", context)
        repo, manifest, view = view_of(repo_key, loop_id)
        note, error = message_of(request)
        state = view.state
        if state is None:
            context = {"repo": repo, "loop_id": loop_id, "problems": [view.error]}
            return templates.TemplateResponse(request, "unreadable.html", context)
        manifest = state.manifest  # as the fold counts it: a cost cap that is not finite is none
        shown = next((r for r in state.rounds if r.number == round), state.last_round)
        process = steer.process(repo, loop_id)
        declared = read_command(manifest.commands.get("start", ""))
        context = {
            "view": view,
            "state": state,
            "manifest": manifest,
            "shown": shown,
            # A link to a round opens the rounds tab; an unknown tab is the overview.
            "tab": tab if tab in TABS else ("rounds" if round is not None else "overview"),
            "hidden": put_aside(config(), repo, loop_id),
            "grid": round_window(state.rounds, shown),
            "rows_shown": ROWS_SHOWN,
            "chart_rounds": CHART_ROUNDS,
            "graph": layout(manifest, shown) if manifest.steps else None,
            "branch": git_branch(repo.path),
            "process": process,
            "log_tail": steer.log_tail(repo, loop_id) if process else "",
            "command": declared,
            "files_mark": files_mark(named_files(repo.path, declared.argv)),
            "confirmed": steer.is_confirmed(repo, loop_id, manifest.commands.get("start", "")),
            "changed_files": steer.changed_files(repo, loop_id, manifest.commands.get("start", "")),
            "runs_elsewhere": runs_elsewhere(view, steer),
            "same_id": same_id_elsewhere(repo.key, loop_id),
            "signed": inbox_marks(repo, state),
            "undelivered": undelivered(repo, state),
            "on_its_way": waiting_there(repo, loop_id),
            "last_there": last_there(repo, loop_id, state.last_event if state else None),
            "unread_there": unread_there(repo, loop_id),
            "charts": charts_of(state),
            "stuck": no_progress_signs(state),
            "report": validate_loop(repo.path, loop_id),
            "caps": caps_of(state),
            "token": token,
            "pulse": pulse_of(repo, loop_id, steer),
            "turn_at": turn_at([view]),
            "note": note,
            "error": error,
        }
        return templates.TemplateResponse(request, "loop.html", context)

    @app.get("/loop/{repo_key}/{loop_id}/pulse", name="loop_pulse")
    def loop_pulse(repo_key: str, loop_id: str) -> JSONResponse:
        found = find_loop(config(), repo_key, loop_id)
        if found is None:
            raise HTTPException(404, "no such loop on this board")
        return JSONResponse({"pulse": pulse_of(found[0], loop_id, steer), "waiting": waiting_now()})

    @app.get("/loop/{repo_key}/{loop_id}/file", response_class=HTMLResponse, name="loop_file")
    def loop_file(request: Request, repo_key: str, loop_id: str, path: str) -> Response:
        repo, manifest, view = view_of(repo_key, loop_id)
        # One spelling for the check and for the read: `a/../x` names `x`, whatever `a` links to.
        path = posixpath.normpath(path)
        if not is_named(path, files_of(repo, manifest)):
            raise HTTPException(404, "this loop names no such file")
        target = inside(repo.path, path)
        body: Markup | None = None
        text = ""
        reason = ""
        if target.suffix.lower() not in TEXT_SUFFIXES:
            reason = "not shown: the board opens only text files it knows"
        else:
            try:
                size, data = read_bounded(repo.path, target)
            except OSError as problem:
                # Gone, or turned into a link, since the path was checked.
                raise HTTPException(404, "no such file in this repository") from problem
            if data is None:
                reason = f"{size // 1000} kB: too large to show here"
            else:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    reason = "not a text file"
        if not reason and target.suffix.lower() in {".md", ".markdown"}:
            body = Markup(MARKDOWN.render(text))
        context = {
            "view": view,
            "manifest": manifest,
            "path": path,
            "body": body,
            "text": text,
            "reason": reason,
        }
        return templates.TemplateResponse(request, "file.html", context)

    @app.post("/loop/{repo_key}/{loop_id}/reply", name="loop_reply")
    def loop_reply(
        repo_key: str,
        loop_id: str,
        token: Annotated[str, Form()],
        tab: Annotated[str, Form()] = "",
        back_to: Annotated[str, Form()] = "",
        text: Annotated[str, Form()] = "",
        choice: Annotated[str, Form()] = "",
        asked_at: Annotated[str, Form()] = "",
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, _, view = view_of(repo_key, loop_id)
        try:
            note = send_reply(repo, loop_id, view.state, text, choice, asked_at=asked_at)
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, back_to=back_to, error=str(problem))
        return back(repo_key, loop_id, tab=tab, back_to=back_to, note=note)

    @app.post("/loop/{repo_key}/{loop_id}/finding", name="loop_settle")
    def loop_settle(
        repo_key: str,
        loop_id: str,
        token: Annotated[str, Form()],
        step: Annotated[str, Form()],
        finding: Annotated[str, Form()],
        resolution: Annotated[str, Form()],
        label: Annotated[str, Form()] = "",
        reason: Annotated[str, Form()] = "",
        tab: Annotated[str, Form()] = "findings",
    ) -> Response:
        """The person settles one open finding: a signed reply naming it, for the loop to close."""
        check_token(token, repo_key, loop_id)
        repo, _, view = view_of(repo_key, loop_id)
        state = view.state
        found = next(
            (
                (run, item)
                for run, item in (state.open_findings if state else ())
                if run.step == step and item.id == finding and run.label == label
            ),
            None,
        )
        if found is None or resolution not in SETTLE_WORDS:
            return back(
                repo_key, loop_id, tab="findings", error="Nothing was sent: that finding is no longer open."
            )
        run, item = found
        pending = state.settling(run, item) if state else None
        if pending and not pending.read:
            return back(
                repo_key,
                loop_id,
                tab=tab,
                note="Already sent. The loop closes the finding at its next round.",
            )
        reason = reason.strip()[:MAX_REPLY_CHARS]
        said = f"{SETTLE_WORDS[resolution]}: {item.text}"[:MAX_REPLY_CHARS]
        ref = FindingRef(step=step, id=finding, label=label or None, resolution=resolution, reason=reason)  # type: ignore[arg-type]
        try:
            store.append_inbox(
                repo.path,
                loop_id,
                "reply",
                said + (f" Why: {reason}" if reason else ""),
                state.last_round.number if state and state.last_round else None,
                keys=board_keys(),
                finding=ref,
            )
        except StoreError as problem:
            return back(repo_key, loop_id, tab="findings", error=str(problem))
        return back(
            repo_key, loop_id, tab="findings", note="Sent. The loop closes the finding at its next round."
        )

    @app.post("/loop/{repo_key}/{loop_id}/stop", name="loop_stop")
    def loop_stop(
        repo_key: str, loop_id: str, token: Annotated[str, Form()], tab: Annotated[str, Form()] = ""
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, _, view = view_of(repo_key, loop_id)
        try:
            note = send_stop(repo, loop_id, view.state)
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, error=str(problem))
        return back(repo_key, loop_id, tab=tab, note=note)

    @app.post("/loop/{repo_key}/{loop_id}/pause", name="loop_pause")
    def loop_pause(
        repo_key: str, loop_id: str, token: Annotated[str, Form()], tab: Annotated[str, Form()] = ""
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, _, view = view_of(repo_key, loop_id)
        state = view.state
        if state and state.pause_requested:
            return back(repo_key, loop_id, tab=tab, note="A pause is already waiting for the loop.")
        if state and state.status == "paused" and not state.resume_requested:
            return back(repo_key, loop_id, tab=tab, note="The loop is already paused.")
        if state and state.status != "paused" and not can_pause(state):
            # Nothing would read it now, and the next start would read it and stand still at once.
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error=f"No pause was sent: this loop is {state.status} and nothing is running to take it.",
            )
        try:
            store.append_inbox(repo.path, loop_id, "pause", keys=board_keys())
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, error=str(problem))
        return back(
            repo_key,
            loop_id,
            tab=tab,
            note="Pause sent. The loop takes it when it next reads its inbox and stands still until Resume.",
        )

    @app.post("/loop/{repo_key}/{loop_id}/resume", name="loop_resume")
    def loop_resume(
        repo_key: str, loop_id: str, token: Annotated[str, Form()], tab: Annotated[str, Form()] = ""
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, _, view = view_of(repo_key, loop_id)
        state = view.state
        if state and state.resume_requested and state.status == "paused":
            return back(repo_key, loop_id, tab=tab, note="A resume is already waiting for the loop.")
        if state and state.status != "paused" and not state.pause_requested:
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error="No resume was sent: this loop is not paused and no pause is waiting for it.",
            )
        try:
            store.append_inbox(repo.path, loop_id, "resume", keys=board_keys())
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, error=str(problem))
        return back(
            repo_key,
            loop_id,
            tab=tab,
            note=f"Resume sent. The loop goes on when it next reads its inbox. {IDLE_SESSION}.",
        )

    @app.post("/loop/{repo_key}/{loop_id}/start", name="loop_start")
    def loop_start(
        repo_key: str,
        loop_id: str,
        token: Annotated[str, Form()],
        tab: Annotated[str, Form()] = "",
        command: Annotated[str, Form()] = "",
        confirm: Annotated[str, Form()] = "",
        again: Annotated[str, Form()] = "",
        files: Annotated[str, Form()] = "",
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, manifest, view = view_of(repo_key, loop_id)
        if command != manifest.commands.get("start", ""):
            # The loop rewrote its command after the page was drawn: run only what the person saw.
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error="Not started: the start command changed. Check it and press again.",
            )
        if command and runs_elsewhere(view, steer) and again != "yes":
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error="Not started: this loop is under way and the board did not start it. "
                "A second copy would write the same files. Tick the box to start one anyway.",
            )
        first = not steer.is_confirmed(repo, loop_id, command)
        if first and confirm != "yes":
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error="Not started: first start of this command. Read it, tick the box, press again.",
            )
        # Read before the process begins: what is remembered is what the page told the person of.
        named = named_files(repo.path, read_command(command).argv)
        if files_mark(named) != files:
            return back(
                repo_key,
                loop_id,
                tab=tab,
                error="Not started: a file the command names changed after this page was drawn. "
                "Look at it and press again.",
            )
        if repo.machine:
            if waiting_there(repo, loop_id):
                return back(
                    repo_key,
                    loop_id,
                    tab=tab,
                    error=f"Not sent: a request is already on its way to {repo.machine}.",
                )
            ask_there(repo, loop_id, "start", command)
            steer.confirm(repo, loop_id, command, named)
            return back(
                repo_key,
                loop_id,
                tab=tab,
                note=f"Start sent to {repo.machine}: the command runs there at the next turn of the sync.",
            )
        try:
            process = steer.start(repo, manifest)
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, error=f"Not started: {problem}.")
        steer.confirm(repo, loop_id, command, named)  # every start: the files are remembered anew
        return back(repo_key, loop_id, tab=tab, note=f"Started: {process.command} (pid {process.pid}).")

    @app.post("/loop/{repo_key}/{loop_id}/kill", name="loop_kill")
    def loop_kill(
        repo_key: str, loop_id: str, token: Annotated[str, Form()], tab: Annotated[str, Form()] = ""
    ) -> Response:
        check_token(token, repo_key, loop_id)
        repo, _, _ = view_of(repo_key, loop_id)
        if repo.machine:
            process = steer.process(repo, loop_id)
            if not (process and process.alive):
                return back(repo_key, loop_id, tab=tab, error=f"Nothing {repo.machine} started is running.")
            if not waiting_there(repo, loop_id):
                ask_there(repo, loop_id, "end")
            return back(
                repo_key,
                loop_id,
                tab=tab,
                note=f"End sent to {repo.machine}: the process is told to end at the next turn of the sync.",
            )
        try:
            ended = steer.kill(repo, loop_id)
        except StoreError as problem:
            return back(repo_key, loop_id, tab=tab, error=f"{problem}.".capitalize())
        if not ended:
            return back(repo_key, loop_id, tab=tab, note="The process had already ended: nothing was sent.")
        return back(repo_key, loop_id, tab=tab, note="The process was told to end.")

    @app.get("/connect", response_class=HTMLResponse, name="connect")
    def connect(request: Request, agent: str = "") -> Response:
        spec = spec_text()
        known = agents(checkout_of(HERE.parents[2]))
        picked = next((item for item in known if item.key == agent), known[0])
        context = {
            "spec": spec,
            "body": Markup(MARKDOWN.render(spec)),
            "agents": known,
            "picked": picked,
            "prompts": prompts(),
        }
        return templates.TemplateResponse(request, "connect.html", context)

    @app.get("/connect/LOOPS.md", name="spec_file")
    def spec_file() -> PlainTextResponse:
        return PlainTextResponse(spec_text(), media_type="text/markdown; charset=utf-8")

    return app


def quiet_machines(config: Config) -> list[tuple[str, Heard]]:
    """The named machines that were not heard from lately, or whose last turn failed, each with
    what is known of it: their loops are shown as they last stood, and the page says so."""
    known = ((name, heard_of(name)) for name in config.machines)
    return [(name, heard) for name, heard in known if heard.quiet() or heard.error]


def runs_elsewhere(view: LoopView, steer: Runner) -> bool:
    """Whether a loop reads as under way although no process the board started is alive: someone
    started it from a terminal or a schedule, and a Start here would run a second copy beside it."""
    if view.state is None or view.state.status not in STARTED_ELSEWHERE:
        return False
    process = steer.process(view.repo, view.loop_id)
    return not (process and process.alive)


def files_of(repo: Repo, manifest: Manifest) -> frozenset[str]:
    """The files this loop names: in its `loop.json`, in its events, and as arguments of its start
    command, and the three files that are the loop. The board opens no other file of the repository."""
    events, _ = store.read_events(repo.path, manifest.id)
    records = [manifest.model_dump(mode="json"), *(event.model_dump(mode="json") for event in events)]
    command = read_command(manifest.commands.get("start", ""))
    folder = store.loop_dir(repo.path, manifest.id).relative_to(repo.path).as_posix()
    own = frozenset(f"{folder}/{name}" for name in (MANIFEST_FILE, EVENTS_FILE, INBOX_FILE))
    return named_paths(records) | frozenset(named_files(repo.path, command.argv)) | own


def last_there(repo: Repo, loop_id: str, wrote_on: datetime | None = None) -> dict[str, object] | None:
    """What a loop's machine said to the last Start or End this board sent it; None where it was
    asked nothing, or the loop is local. It is shown for a day, and a refusal only until the loop
    wrote a later line (`wrote_on`): it ran since, started some other way."""
    told = heard_of(repo.machine).loop(repo.path.name, loop_id).get("last") if repo.machine else None
    if not isinstance(told, dict):
        return None
    try:
        at = datetime.fromisoformat(str(told.get("at")))
    except ValueError:
        return None
    ok = told.get("ok") is True
    if now() - at > LAST_SAID_KEPT or (not ok and wrote_on is not None and wrote_on > at):
        return None
    return {"do": told.get("do"), "ok": ok, "text": str(told.get("text") or ""), "at": at}


def unread_there(repo: Repo, loop_id: str) -> str:
    """Why a loop's machine could not read the loop at the last turn of the sync, "" where it could:
    the page then shows the loop as it last stood."""
    return (
        str(heard_of(repo.machine).loop(repo.path.name, loop_id).get("error") or "") if repo.machine else ""
    )


def undelivered(repo: Repo, state: LoopState) -> frozenset[str]:
    """The inbox entries of a loop on another machine that have not reached that machine yet: the
    sync carries them on its next turn."""
    if not repo.machine:
        return frozenset()
    held = heard_of(repo.machine).loop(repo.path.name, state.manifest.id).get("held")
    there = frozenset(held) if isinstance(held, list) else frozenset()
    return frozenset(item.entry.id for item in state.inbox) - there


def inbox_marks(repo: Repo, state: LoopState) -> dict[str, bool | None]:
    """For each inbox entry, whether this board signed it; None where the board has no key yet.
    For a loop on another machine, whether that machine trusts the line."""
    if repo.machine:
        doubted = untrusted_there(repo, state.manifest.id)
        return {item.entry.id: item.entry.id not in doubted for item in state.inbox}
    keys, loop_id = read_board_keys(), state.manifest.id
    folder = store.loop_dir(repo.path, loop_id)
    earlier = earlier_marks(folder)
    return {
        item.entry.id: is_from_board(item.entry.body(), keys, folder, loop_id, earlier)
        for item in state.inbox
    }


@dataclass(frozen=True)
class RoundWindow:
    """The rounds one page draws as columns, and the round to ask for to see the ones before or after."""

    rounds: tuple[RoundState, ...]
    earlier: int | None = None
    later: int | None = None


def round_window(rounds: tuple[RoundState, ...], shown: RoundState | None) -> RoundWindow:
    """The stretch of at most GRID_ROUNDS rounds that holds the round shown, counted in whole
    stretches from the latest round back, so the newest stretch is always full."""
    place = next(
        (n for n, round_ in enumerate(rounds) if shown and round_.number == shown.number), len(rounds) - 1
    )
    end = len(rounds) - (len(rounds) - 1 - place) // GRID_ROUNDS * GRID_ROUNDS
    start = max(0, end - GRID_ROUNDS)
    return RoundWindow(
        rounds[start:end],
        earlier=rounds[start - 1].number if start > 0 else None,
        later=rounds[min(end + GRID_ROUNDS, len(rounds)) - 1].number if end < len(rounds) else None,
    )


def turn_at(views: list[LoopView]) -> int | None:
    """The next moment, in epoch seconds, at which one of these loops changes status with no file
    written: a sleeping loop's promise runs out. The pulse is built from file stats and cannot
    know it, so the page is told when to look again. None where no such moment lies ahead."""
    at = now()
    ahead = [
        view.state.turns_at
        for view in views
        if view.state and view.state.turns_at and at < view.state.turns_at <= at + TURN_HORIZON
    ]
    return int(min(ahead).timestamp()) + 1 if ahead else None


def pulse_of(repo: Repo, loop_id: str, steer: Runner) -> str:
    process = steer.process(repo, loop_id)
    alive = "1" if process and process.alive else "0"
    try:
        log_size = steer.log_path(repo, loop_id).stat().st_size
    except OSError:
        log_size = 0
    return f"{store.fingerprint(repo.path, loop_id)}.{alive}.{log_size}"


def board_hosts(port: int, names: list[str] | tuple[str, ...] = ()) -> frozenset[str]:
    """The host names the board answers to: its own address, and the plain names the person adds.

    An added name reaches the board only through a proxy on this machine that forwards to
    127.0.0.1, such as `tailscale serve`; the board itself never listens anywhere else.
    """
    added = set()
    for name in names:
        # A full name may be written with its closing dot; a browser's Host header carries it without.
        plain = name.strip().lower().removesuffix(".")
        if not HOST_NAME.fullmatch(plain):
            raise StoreError(f"not a plain host name: {name!r} (no scheme, port, path or wildcard)")
        added.add(plain)
    return frozenset({f"{HOST}:{port}", f"localhost:{port}", *added})


def session_for(port: int) -> Session:
    """A new key for a board on this port. Browsers keep one cookie jar per host name, whatever the
    port, so the cookie is named after the port and two boards do not log each other out."""
    return Session(cookie_name=f"{COOKIE_NAME}-{port}")


def entry_address(port: int, session: Session) -> str:
    """The address `serve` prints: opening it lets that browser in."""
    return f"http://{HOST}:{port}{session.entry_path}"


def named_sessions_for(port: int, names: list[str] | tuple[str, ...] = ()) -> dict[str, Session]:
    """A session of its own for each host name the person adds, by the name as a request gives it.

    Each has its own key and issues its own cookie once, so the browser on the laptop and the one
    that reaches the board by a name are let in independently, and neither's key or cookie counts
    for the other. The cookie is marked `Secure`: the proxy is taken to serve HTTPS.
    """
    own = board_hosts(port)
    return {
        name: Session(cookie_name=f"{COOKIE_NAME}-{port}", secure=True)
        for name in sorted(board_hosts(port, names) - own)
    }


def named_entry_address(name: str, session: Session) -> str:
    """The entry under a host name a proxy on this machine forwards, with that name's own key: the
    address for the browser that reaches the board by that name. The proxy is taken to serve HTTPS."""
    return f"https://{name.strip().lower().removesuffix('.')}{session.entry_path}"


def serve(port: int, session: Session, named_sessions: Mapping[str, Session] | None = None) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    named = dict(named_sessions or {})
    runner = Runner()
    # Beside the board, never in a request: it sends only where the config names an address.
    notifier = Notifier(
        lambda at: views_to_tell(load_config(), runner, at),
        lambda: read_settings(own_config()),
        base=f"http://{HOST}:{port}",
    )
    notifier.start()
    taken: list[int] = []

    def ended(signum: int, frame: object) -> None:
        taken.append(signum)
        raise SystemExit(128 + signum)

    # The server hands a signal that ended it back to the handler that was there before, which
    # for SIGTERM ends the process on the spot: with this one the lines below still run.
    main = threading.current_thread() is threading.main_thread()
    before = signal.signal(signal.SIGTERM, ended) if main else None
    try:
        uvicorn.run(
            create_app(
                runner=runner,
                allowed_hosts=board_hosts(port, list(named)),
                session=session,
                named_sessions=named,
            ),
            host=HOST,
            port=port,
            log_level="warning",
        )
    finally:
        notifier.stop()
        if main:
            signal.signal(signal.SIGTERM, before)
        if taken:
            signal.raise_signal(taken[0])  # and ends as a process that was ended by it
