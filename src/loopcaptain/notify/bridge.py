"""The Telegram bridge: a message when a loop needs the person, and their answer back into its inbox.

Only chats in `telegram.chats` are written to or listened to. An answer goes through the same
checks and ends in the same signed inbox line as the board's forms (`board/answer.py`). Nothing
from a chat can start a loop or run anything. What it remembers (the last update read, the
alerts sent, which button means what) lives in `telegram.json` in the board's state folder.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from loopcaptain.board.answer import send_reply, send_stop
from loopcaptain.board.discover import Config, LoopView, Repo, find_loop, find_repos, load_loop
from loopcaptain.board.overview import is_old
from loopcaptain.board.steer import Runner, silent_machines, views_as_shown, write_private
from loopcaptain.notify.alerts import (
    SETTLED,
    Alert,
    alerts_of,
    alerts_of_loop,
    home_of,
    marks_of,
    question_mark,
    to_send,
)
from loopcaptain.notify.settings import TelegramSettings
from loopcaptain.notify.telegram import (
    MAX_CALLBACK_BYTES,
    MAX_TEXT,
    Bot,
    Json,
    TelegramError,
    clipped,
    units,
)
from loopcaptain.protocol.models import Manifest, now
from loopcaptain.protocol.state import LoopState, OpenQuestion
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.telegram")

STATE_FILE = "telegram.json"
#: How many buttons, shown questions and unseen loops' news are remembered; older ones go first.
KEEP = 500
#: How many loops are remembered as seen; more than a board holds.
KEEP_SEEN = 5000
#: How long `--pair` waits for the code.
PAIR_WAIT_S = 300
#: How many of a question's choices become buttons; the message says how many more there are.
MAX_CHOICES = 8
#: A button's label is cut to this: Telegram refuses an empty one, and a long one fills the screen.
MAX_LABEL = 64
#: How often a message Telegram refuses as wrong is tried before the bridge gives up on it.
MAX_TRIES = 3
BACKOFF_S = (5, 15, 60)
#: How long news is tried while every chat is gone for good (blocked the bot, was deleted).
GONE_AFTER = timedelta(hours=24)
STATUS_REPLY_LIMIT = 40
MOVED_ON = "Not sent: the loop has moved on since that message. Send /status."


@dataclass(frozen=True)
class Sender:
    """Who sent the pairing code: the chat's id, and the name Telegram gives for the person, for
    the one at the terminal to check before the chat is allowed."""

    chat: int
    name: str


def sender_name(person: object) -> str:
    """A name as a terminal can show it: what Telegram says of the sender is a stranger's text."""

    def plain(value: object, limit: int) -> str:
        shown = "".join(char for char in str(value or "") if char.isprintable())
        return " ".join(shown.split())[:limit]

    who = person if isinstance(person, dict) else {}
    name = plain(f"{who.get('first_name') or ''} {who.get('last_name') or ''}", 40) or "no name given"
    user = plain(who.get("username"), 32)
    return f"{name} (@{user})" if user else name


@dataclass(frozen=True)
class Memory:
    offset: int = 0
    sent: tuple[str, ...] = ()
    started: bool = False
    #: The loops seen on the board and not hidden, as their alerts' keys begin; None in a memory
    #: written before they were kept, which takes the loops it then finds as seen.
    seen: tuple[str, ...] | None = None
    #: button id -> what it does: {"do": "reply"|"stop", "repo", "home", "loop", "question", "asked",
    #: "choice"}; "home" is where the repository is, by which it is found, "repo" its key on the board,
    #: and for a stop the "news" it was shown with, the "round" and when that round "ended"
    buttons: dict[str, dict[str, str]] = field(default_factory=dict)
    #: message id -> the question it showed, so a reply in words can answer it
    asked: dict[str, dict[str, str]] = field(default_factory=dict)
    #: alert key -> the message not delivered yet: {"rows": its buttons, "made": the setting and
    #: the round they were made under, "tries": how often Telegram refused it, "since": when
    #: every chat was first found gone}
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: alert key of a told question the loop waits for only so long -> {"repo", "loop", "title",
    #: "round", "due", "default"}: when "due" passes unanswered, that is said once
    deadlines: dict[str, dict[str, str]] = field(default_factory=dict)


def recent[Kept](items: dict[str, Kept]) -> dict[str, Kept]:
    return dict(list(items.items())[-KEEP:])


def label_of(text: str, fallback: str = "") -> str:
    """A button's label as Telegram takes it: not empty, on one line, cut; "" where there is none."""
    plain = " ".join(text.split()) or " ".join(fallback.split())
    return plain if len(plain) <= MAX_LABEL else plain[: MAX_LABEL - 1] + "…"


def read_memory(path: Path) -> Memory:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Memory()
    except (OSError, ValueError) as error:
        log.warning("%s unreadable, starting afresh: %s", path.name, type(error).__name__)
        return Memory()
    if not isinstance(data, dict):
        log.warning("%s is not an object, starting afresh", path.name)
        return Memory()
    try:
        return memory_of(data)
    except (TypeError, ValueError, AttributeError) as error:
        log.warning("%s malformed, starting afresh: %s", path.name, type(error).__name__)
        return Memory()


def memory_of(data: dict[str, Any]) -> Memory:
    return Memory(
        offset=int(data.get("offset", 0)),
        sent=tuple(data.get("sent", ())),
        started=bool(data.get("started", False)),
        seen=tuple(data["seen"]) if "seen" in data else None,
        buttons=dict(data.get("buttons", {})),
        asked=dict(data.get("asked", {})),
        drafts={str(key): dict(draft) for key, draft in dict(data.get("drafts", {})).items()},
        deadlines={str(key): dict(due) for key, due in dict(data.get("deadlines", {})).items()},
    )


def write_memory(path: Path, memory: Memory) -> None:
    data = {
        "offset": memory.offset,
        "sent": list(memory.sent),
        "started": memory.started,
        **({} if memory.seen is None else {"seen": list(memory.seen)}),
        "buttons": recent(memory.buttons),
        "asked": recent(memory.asked),
        "drafts": recent(memory.drafts),
        "deadlines": recent(memory.deadlines),
    }
    # A crash mid-write must not lose what was sent and read: write aside, then swap in.
    aside = path.with_suffix(".json.tmp")
    write_private(aside, json.dumps(data, indent=1))
    os.replace(aside, path)


def place_of(alert: Alert) -> dict[str, str]:
    """Which loop a button, a shown question or a deadline is about. "home" finds the repository
    again by where it is; "repo" is its key on the board then, for a line of text or a link."""
    return {"repo": alert.repo.key, "home": home_of(alert.repo), "loop": alert.loop_id}


def asking_of(question: OpenQuestion) -> dict[str, str]:
    """Which asking a message showed, by id and by time, as the board's form names it: a loop may
    ask again under the same id, and an answer to the earlier asking is not one to the later."""
    return {"question": question.id or "", "asked": question.asked.isoformat()}


def standing(state: LoopState) -> dict[str, str]:
    """Where a loop stands, for a stop button to name: its last round and, where that round has
    ended, when. A round started again ends at another time."""
    last = state.last_round
    ended = last.finished.isoformat() if last and last.finished else ""
    return {"round": str(last.number if last else 0), "ended": ended}


def loop_link(settings: TelegramSettings, repo_key: str, loop_id: str) -> str:
    if not settings.board_url:
        return ""
    return f"{settings.board_url}/loop/{quote(repo_key)}/{quote(loop_id)}"


def moment(when: datetime) -> str:
    """A time for a message: in UTC and saying so, as the phone may be in another zone than the laptop."""
    return f"{when:%Y-%m-%d %H:%M} UTC"


def fitted(room: int, texts: list[str]) -> list[str]:
    """Each text cut to its share of `room` units, the shortest first: what one does not need is
    left to the others."""
    cut_to: dict[int, str] = {}
    by_length = sorted(range(len(texts)), key=lambda place: units(texts[place]))
    for turn, place in enumerate(by_length):
        cut_to[place] = clipped(texts[place], max(room, 0) // (len(texts) - turn))
        room -= units(cut_to[place])
    return [cut_to[place] for place in range(len(texts))]


def deadline_line(question: OpenQuestion, default: str) -> str:
    """What happens without an answer, for a question the loop waits for only so long; "" otherwise.
    `default` is the loop's text, so the caller passes it only with `text: full`."""
    due = question.gives_up
    if due is None:
        return ""
    goes_on = f"the loop goes on with: {default}" if default else "the loop goes on."
    return f"Without an answer by {moment(due)} {goes_on}"


def message_text(settings: TelegramSettings, alert: Alert) -> str:
    """One alert in words, within what Telegram takes: the headline, the deadline and the link
    come first, and the loop's own long texts (the question, the default) share what is left."""
    last = alert.state.last_round
    question = alert.question
    round_ = (question.round if question else None) or (last.number if last else None)
    full = settings.text == "full"
    head = f"{alert.headline}\n{alert.repo.key}" + (f" · round {round_}" if round_ else "")
    words = ""
    if full and question:
        words = question.text
    elif full and alert.status in ("stalled", "failed"):
        words = alert.state.last_line
    invited = full and alert.takes_reply and question and not question.options
    hint = "\nReply to this message to answer." if invited else ""
    left_out = len(question.options) - MAX_CHOICES if full and question else 0
    if left_out > 0:
        hint = f"\n{left_out} more choice{' is' if left_out == 1 else 's are'} on the board."
    default = question.default_text if full and question and question.gives_up else ""
    link = loop_link(settings, alert.repo.key, alert.loop_id)

    def laid_out(words: str, default: str) -> str:
        deadline = deadline_line(question, default) if question else ""
        parts = [head, f"\n\n{words}" if words else "", hint]
        return "".join([*parts, f"\n\n{deadline}" if deadline else "", f"\n\n{link}" if link else ""])

    # Measured with one character in each place a long text goes, which is then given back.
    room = MAX_TEXT - units(laid_out(words[:1] and "x", default[:1] and "x")) + bool(words) + bool(default)
    return laid_out(*fitted(room, [words, default]))


def ran_out_text(settings: TelegramSettings, kept: dict[str, str], due: datetime) -> str:
    """That a told question's time passed unanswered, the default cut so the link stays."""
    round_ = f" · round {kept['round']}" if kept.get("round") else ""
    link = loop_link(settings, kept.get("repo", ""), kept.get("loop", ""))

    def laid_out(default: str) -> str:
        went = f"The loop goes on with: {default}" if default else "The loop goes on without it."
        lines = [f"{kept.get('title', '')}: no answer came by {moment(due)}. {went}"]
        return "\n".join([*lines, kept.get("repo", "") + round_, *(["", link] if link else [])])

    default = kept.get("default", "") if settings.text == "full" else ""
    return laid_out(clipped(default, MAX_TEXT - units(laid_out("x")) + 1))


class Bridge:
    def __init__(
        self,
        bot: Bot,
        settings: TelegramSettings,
        config: Callable[[], Config],
        state_dir: Path,
        reload: Callable[[], TelegramSettings] | None = None,
    ) -> None:
        self.bot = bot
        self.settings = settings
        #: Reads the settings anew before each pass, so a chat taken off the list is told and
        #: heard no longer without a restart; None keeps the ones given.
        self.reload = reload
        self.config = config
        self.path = state_dir / STATE_FILE
        #: Reads which loops the board started and are alive, from the records in its state folder.
        self.runner = Runner(state_dir)
        self.memory = read_memory(self.path)

    def save(self, memory: Memory) -> None:
        self.memory = memory
        write_memory(self.path, memory)

    def button(self, memory: Memory, label: str, action: dict[str, str]) -> tuple[Memory, Json]:
        ident = secrets.token_hex(6)
        assert 1 <= len(ident.encode()) <= MAX_CALLBACK_BYTES
        return replace(memory, buttons={**memory.buttons, ident: action}), {
            "text": label,
            "callback_data": ident,
        }

    def buttons_for(self, memory: Memory, alert: Alert) -> tuple[Memory, list[list[Json]]]:
        where = place_of(alert)
        rows: list[list[Json]] = []
        question = alert.question
        if self.settings.text == "full" and question:
            for option in question.options[:MAX_CHOICES]:
                label = label_of(option.label, option.id)
                if not label or not option.id:
                    continue  # nothing to show, or nothing a press could name
                action = {**where, **asking_of(question), "do": "reply", "choice": option.id}
                memory, pressed = self.button(memory, label, action)
                rows.append([pressed])
        if alert.status not in SETTLED and not alert.state.stop_requested:
            # A stop is pressed on what the message said; once the loop has moved on, it is refused.
            action = {**where, "do": "stop", "news": alert.key, **standing(alert.state)}
            memory, pressed = self.button(memory, "Stop after this round", action)
            rows.append([pressed])
        return memory, rows

    def notify(self) -> int:
        """Send every alert not sent before to every allowed chat; return how many went out."""
        if not self.settings.chats:
            return 0  # nobody to tell: nothing counts as told, and all of it is news to the first chat
        # As the first page counts them: a loop the person hid, and one that stopped short
        # weeks ago, are no alarm.
        shown, hidden = self.shown_and_hidden()
        # A machine not heard from lately: its loops are listed as they last stood, and no news.
        silent = silent_machines(self.config())
        views = [view for view in shown if not is_old(view) and view.repo.machine not in silent]
        alerts = alerts_of(views)
        sent = frozenset(self.memory.sent)
        here = {marks_of(view.repo, view.loop_id)[0] for view in shown}
        # A memory from before loops were kept as seen saw every loop that is here now.
        known = self.memory.seen if self.memory.started else ()
        seen_before = here if known is None else frozenset(known)
        fresh = to_send(alerts, sent, first_seen=frozenset(here - seen_before))
        # A hidden loop is forgotten, so what it did while hidden is no news when it is shown again.
        away = {marks_of(view.repo, view.loop_id)[0] for view in hidden}
        seen = (*(mark for mark in known or () if mark not in here | away), *sorted(here))[-KEEP_SEEN:]
        # What was sent stays sent while it is still so, and for the last KEEP pieces of news
        # after: a loop that leaves a status and comes back to it in the same round (silent,
        # awake, silent) has been told already.
        current = {alert.key for alert in alerts}
        news = {alert.key for alert in fresh}
        past = tuple(key for key in self.memory.sent if key not in current)[-KEEP:]
        # What is so now and is not about to be sent counts as sent: told before, or left out on
        # the first run.
        settled = tuple(alert.key for alert in alerts if alert.key not in news)
        drafts = {key: draft for key, draft in self.memory.drafts.items() if key in news}
        self.save(replace(self.memory, started=True, seen=seen, sent=(*past, *settled), drafts=drafts))
        self.tell_what_ran_out()
        told = 0
        for alert in fresh:
            try:
                memory = self.deliver(self.memory, alert)
            except TelegramError as problem:
                if problem.for_good:
                    self.save(self.unreachable(self.memory, alert, problem))
                    continue  # no chat is there to take it: not sent, and tried again for a while
                if not problem.rejected:
                    raise  # nothing gets through just now: all of it is tried again later
                self.save(self.refused(self.memory, alert, problem))
                continue  # this message is wrong; the next one need not be
            told += 1
            memory = self.with_deadline(memory, alert)
            self.save(replace(self.forget_draft(memory, alert.key), sent=(*memory.sent, alert.key)))
        return told

    @staticmethod
    def with_deadline(memory: Memory, alert: Alert) -> Memory:
        """Remember when a told question runs out, so that can be said when it does."""
        due = alert.question.gives_up if alert.question else None
        if alert.question is None or due is None:
            return memory
        kept = {
            **place_of(alert),
            "title": alert.title,
            "round": str(alert.question.round or ""),
            "due": due.isoformat(),
            "default": alert.question.default_text,
        }
        return replace(memory, deadlines={**memory.deadlines, alert.key: kept})

    def ran_out(self, key: str, kept: dict[str, str], due: datetime) -> bool:
        """Whether the question was still open when its time ran out: read as of that moment, an
        answered or closed one is gone, and one nobody answered is still there, whatever the
        loop or the person wrote after. A loop that had ended by then goes on with nothing."""
        found = self.locate(kept)
        state = load_loop(found[0], kept.get("loop", ""), at=due).state if found else None
        if found is None or state is None or state.status in SETTLED:
            return False
        marks = marks_of(found[0], kept.get("loop", ""))
        return any(
            f"{mark}:question:{question_mark(question)}" == key
            for question in state.questions
            for mark in marks
        )

    def put_off(self, key: str, kept: dict[str, str], due: datetime) -> bool:
        """Whether the question still waits past `due`: a pause holds the loop, or held it for a
        while, and the time a loop stands paused does not count toward a question's timeout. The
        moment it runs out at now is remembered in place of `due`; while the pause lasts there is
        none, and `due` is weighed again at the next pass."""
        view = self.find(kept)
        state = view.state if view else None
        marks = marks_of(view.repo, view.loop_id) if view else ()
        waits = next(
            (
                question
                for question in (state.questions if state else ())
                if any(f"{mark}:question:{question_mark(question)}" == key for mark in marks)
            ),
            None,
        )
        if waits is None:
            return False
        later = waits.gives_up
        if later is not None and later <= due:
            return False
        if later is not None:
            moved = {**self.memory.deadlines, key: {**kept, "due": later.isoformat()}}
            self.save(replace(self.memory, deadlines=moved))
        return True

    def tell_what_ran_out(self) -> None:
        """Say once, for each told question whose time has passed without an answer, that the loop
        went on. A question answered or closed in time is only forgotten."""
        for key, kept in list(self.memory.deadlines.items()):
            try:
                due = datetime.fromisoformat(kept.get("due", ""))
            except ValueError:
                due = None
            if due is not None and due > now():
                continue
            if due is not None and self.put_off(key, kept, due):
                continue
            if due is not None and self.ran_out(key, kept, due):
                self.tell_every_chat(ran_out_text(self.settings, kept, due))
            deadlines = {name: other for name, other in self.memory.deadlines.items() if name != key}
            self.save(replace(self.memory, deadlines=deadlines))

    def tell_every_chat(self, text: str) -> None:
        """A plain message to every chat. While Telegram takes nothing (no network, too many
        requests) the error propagates and it is said later; any other failure is logged."""
        delivered = 0
        later: TelegramError | None = None
        for chat in sorted(self.settings.chats):
            try:
                self.bot.send(chat, text)
                delivered += 1
            except TelegramError as problem:
                log.warning("one chat did not get it: %s", problem)
                later = problem if not (problem.for_good or problem.rejected) else later
        if later is not None and delivered == 0:
            raise later

    @staticmethod
    def forget_draft(memory: Memory, key: str, buttons_too: bool = False) -> Memory:
        draft = memory.drafts.get(key, {})
        gone = {button["callback_data"] for row in draft.get("rows", []) for button in row}
        buttons = {
            ident: action for ident, action in memory.buttons.items() if not (buttons_too and ident in gone)
        }
        drafts = {name: other for name, other in memory.drafts.items() if name != key}
        return replace(memory, drafts=drafts, buttons=buttons)

    def refused(self, memory: Memory, alert: Alert, problem: TelegramError) -> Memory:
        """Count one more try of a message Telegram refuses as wrong; past MAX_TRIES it is given up:
        logged, counted as sent, its buttons forgotten, so it holds nothing back and is not tried for ever."""
        draft = memory.drafts.get(alert.key, {})
        tries = int(draft.get("tries", 0)) + 1
        if tries < MAX_TRIES:
            return replace(memory, drafts={**memory.drafts, alert.key: {**draft, "tries": tries}})
        about = f"{alert.repo.key}/{alert.loop_id} ({alert.status})"
        log.warning("gave up on telling about %s after %d tries: %s", about, tries, problem)
        memory = self.forget_draft(memory, alert.key, buttons_too=True)
        return replace(memory, sent=(*memory.sent, alert.key))

    def unreachable(self, memory: Memory, alert: Alert, problem: TelegramError) -> Memory:
        """Keep an alert unsent while every chat is gone for good, so it arrives once the person
        lets the bot in again; past GONE_AFTER it is given up like a refused one, so a chat that
        never comes back is not tried for ever and holds no buttons."""
        draft = memory.drafts.get(alert.key, {})
        try:
            since = datetime.fromisoformat(str(draft.get("since", "")))
        except ValueError:
            since = now()
        if now() - since < GONE_AFTER:
            return replace(memory, drafts={**memory.drafts, alert.key: {**draft, "since": since.isoformat()}})
        about = f"{alert.repo.key}/{alert.loop_id} ({alert.status})"
        log.warning("gave up on telling about %s, no chat took it for a day: %s", about, problem)
        memory = self.forget_draft(memory, alert.key, buttons_too=True)
        return replace(memory, sent=(*memory.sent, alert.key))

    def deliver(self, memory: Memory, alert: Alert) -> Memory:
        """Send one alert to every chat. When no chat took it, the error propagates and the alert
        is tried again, with the buttons made for it the first time: a retry mints none, unless
        what they were made under (`made`: the text setting, the loop's round) has changed
        since; then they are forgotten and made anew. Once one chat has it, a chat that failed is
        logged and skipped, so no chat gets it twice."""
        draft = memory.drafts.get(alert.key)
        made = {"text": self.settings.text, **standing(alert.state)}
        if draft is None or draft.get("made") != made:
            # Nobody has the earlier buttons: with `text: minimal` now, no choice may stay one,
            # and "after this round" means the round the message arrives in.
            counted = {name: value for name, value in (draft or {}).items() if name in ("tries", "since")}
            memory, rows = self.buttons_for(self.forget_draft(memory, alert.key, buttons_too=True), alert)
            kept = {"tries": 0, **counted, "rows": rows, "made": made}
            memory = replace(memory, drafts={**memory.drafts, alert.key: kept})
            self.save(memory)  # the buttons work as soon as any chat shows them
        else:
            rows = draft["rows"]
        text = message_text(self.settings, alert)
        failed: TelegramError | None = None
        gone: TelegramError | None = None
        delivered = 0
        for chat in sorted(self.settings.chats):
            try:
                message_id = self.bot.send(chat, text, rows)
            except TelegramError as problem:
                log.warning("one chat did not get it: %s", problem)
                if problem.for_good:
                    gone = problem
                elif failed is None or failed.rejected:
                    failed = problem  # of several, one that may pass later is the one to report
                continue
            delivered += 1
            if alert.question and alert.takes_reply and self.settings.text == "full":
                # With or without an id: a question that names none is known by when it was asked.
                shown = {**place_of(alert), **asking_of(alert.question)}
                memory = replace(memory, asked={**memory.asked, f"{chat}:{message_id}": shown})
        unsent = failed or gone
        if delivered == 0 and unsent is not None:
            raise unsent
        return memory

    def shown_and_hidden(self) -> tuple[list[LoopView], list[LoopView]]:
        every = self.views()
        return [view for view in every if not view.hidden], [view for view in every if view.hidden]

    def views(self) -> list[LoopView]:
        """Every loop as the board's pages show it (`views_as_shown`), so a chat and a page agree."""
        return views_as_shown(self.config(), self.runner)

    def locate(self, kept: dict[str, str]) -> tuple[Repo, Manifest] | None:
        """The loop something remembered names: by where its repository is, since its key on the
        board changes when a second folder of the same name is watched; by that key for what was
        remembered before the place was kept."""
        config = self.config()
        home, loop_id = kept.get("home"), kept.get("loop", "")
        if home is None:
            return find_loop(config, kept.get("repo", ""), loop_id)
        key = next((repo.key for repo in find_repos(config) if home_of(repo) == home), None)
        return find_loop(config, key, loop_id) if key is not None else None

    def find(self, kept: dict[str, str]) -> LoopView | None:
        found = self.locate(kept)
        if not found:
            return None
        loop_id = kept.get("loop", "")
        process = self.runner.process(found[0], loop_id)
        return load_loop(found[0], loop_id, process_alive=bool(process and process.alive))

    def act(self, action: dict[str, str], text: str = "") -> str:
        view = self.find(action)
        if view is None:
            return "That loop is no longer on the board."
        news = action.get("news")
        if news is not None and not any(news in alert.keys for alert in alerts_of_loop(view)):
            return MOVED_ON
        if action.get("do") == "stop" and view.state and self.moved_on(view.state, action):
            return MOVED_ON
        if action.get("do") == "reply" and not action.get("question") and self.shown_later(view, action):
            return "Not sent: the loop shows another question first. Answer that one, then reply here again."
        try:
            if action.get("do") == "stop":
                return send_stop(view.repo, view.loop_id, view.state)
            return send_reply(
                view.repo,
                view.loop_id,
                view.state,
                text,
                action.get("choice", ""),
                action.get("question", ""),
                action.get("asked", ""),
            )
        except StoreError as problem:
            return str(problem)

    @staticmethod
    def moved_on(state: LoopState, action: dict[str, str]) -> bool:
        """Whether a stop button is from a round the loop has left: "after this round" meant the
        round its message named, not a later one and not the same round started again. A button
        made before rounds were kept names none and is held to its news alone."""
        if "round" not in action:
            return False
        now_at = standing(state)
        ended = action.get("ended", "")
        return now_at["round"] != action["round"] or bool(ended and now_at["ended"] != ended)

    @staticmethod
    def shown_later(view: LoopView, action: dict[str, str]) -> bool:
        """Whether the question a message showed, one without an id, is open but not the one shown
        first. A reply that names no question answers the one shown first, so it has to wait."""
        state = view.state
        if state is None or state.question is None:
            return False
        asked = action.get("asked", "")
        still_open = any(not one.id and one.asked.isoformat() == asked for one in state.questions)
        return still_open and state.question.asked.isoformat() != asked

    def status_text(self) -> str:
        every = self.views()
        views = [view for view in every if not view.hidden]
        lines = [
            f"{view.title} · {view.repo.key}: {view.state.status if view.state else 'unreadable'}"
            for view in views
        ]
        more = len(lines) - STATUS_REPLY_LIMIT
        shown = lines[:STATUS_REPLY_LIMIT] + ([f"and {more} more"] if more > 0 else [])
        hidden = len(every) - len(views)
        if hidden:
            shown.append(f"{hidden} hidden loop{' is' if hidden == 1 else 's are'} left out.")
        return "\n".join(["No loops on the board.", *shown] if not views else shown)

    def handle(self, update: Json) -> None:
        callback = update.get("callback_query")
        if callback:
            self.handle_press(callback)
            return
        message = update.get("message") or {}
        chat = self.allowed(message.get("chat"))
        if chat is None:
            log.info("ignored a message from a chat that is not allowed")
            return
        self.handle_message(chat, message)

    def allowed(self, chat: object) -> int | None:
        """The chat's id when it is listed and private: in a group, every member could steer."""
        if not isinstance(chat, dict) or chat.get("type") != "private":
            return None
        ident = chat.get("id")
        return ident if isinstance(ident, int) and ident in self.settings.chats else None

    def handle_press(self, callback: Json) -> None:
        chat = self.allowed((callback.get("message") or {}).get("chat"))
        action = self.memory.buttons.get(str(callback.get("data", ""))) if chat is not None else None
        if chat is None:
            log.info("ignored a button from a chat that is not allowed, or from a message gone")
        answer = self.act(action) if action else "That button has expired; open the board."
        try:
            self.bot.acknowledge(str(callback.get("id", "")), answer)
        except TelegramError as problem:  # a press from long ago can no longer be acknowledged
            log.info("%s", problem)
        if chat is not None:
            self.bot.send(chat, answer)

    def handle_message(self, chat: int, message: Json) -> None:
        text = str(message.get("text") or "").strip()
        replied = (message.get("reply_to_message") or {}).get("message_id")
        shown = self.memory.asked.get(f"{chat}:{replied}") if replied else None
        if shown:
            self.bot.send(chat, self.act({**shown, "do": "reply"}, text))
        elif text.startswith("/status"):
            self.bot.send(chat, self.status_text())
        elif replied:
            # Nothing was invited there: a message without the question's text, or one too old.
            self.bot.send(chat, "Not sent: that message takes no reply. Open the board to answer.")
        elif self.settings.text == "full":
            self.bot.send(chat, "Send /status for every loop, or reply to a question's message to answer it.")
        else:
            self.bot.send(chat, "Send /status for every loop.")

    def poll(self) -> None:
        waiting = self.bot.updates(self.memory.offset)
        # That call waits up to half a minute, and a chat taken off the list meanwhile is heard
        # no longer: who is allowed is read again before any update is marked read or handled.
        # Where it cannot be read, the updates stay with Telegram for the next pass.
        self.refresh()
        for update in self.marked_read(waiting):
            try:
                self.handle(update)
            except Exception as problem:
                log.warning("one update failed: %s", type(problem).__name__)

    def read_updates(self) -> list[Json]:
        return self.marked_read(self.bot.updates(self.memory.offset))

    def marked_read(self, waiting: list[Json]) -> list[Json]:
        """The updates worth handling, all marked read before any is handled, so a bad one is never
        read twice."""
        updates = []
        for update in waiting:
            if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
                log.warning("skipped an update without an id")
                continue
            self.save(replace(self.memory, offset=update["update_id"] + 1))
            updates.append(update)
        return updates

    def pair(self, code: str, wait_s: float = PAIR_WAIT_S) -> Sender:
        """Wait for `code` from a private chat and return who sent it; anything else is ignored.
        Nothing is said to that chat and nothing is allowed here: the caller asks the person first."""
        until = time.monotonic() + wait_s
        while True:
            for update in self.read_updates():
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                ident = chat.get("id")
                words = str(message.get("text") or "").split()
                if chat.get("type") != "private" or not isinstance(ident, int) or ident <= 0:
                    continue
                if code in words:
                    return Sender(ident, sender_name(message.get("from")))
            if time.monotonic() >= until:
                raise StoreError("no chat sent the code in time")

    def welcome(self, chat: int) -> None:
        self.bot.send(chat, "Paired. This chat now hears from your loops.")

    def refresh(self) -> None:
        """Take the settings as the config holds them now. Where they cannot be read, the pass
        ends here, before anything is sent or accepted: who is allowed is not known."""
        if self.reload is None:
            return
        try:
            self.settings = self.reload()
        except StoreError:
            # Without the reason: it may quote a line of the file.
            raise StoreError(
                "the telegram settings cannot be read: nothing is sent or accepted until they can"
            ) from None

    @staticmethod
    def backoff(failures: int) -> int:
        return BACKOFF_S[min(failures, len(BACKOFF_S) - 1)]

    def run(self, rounds: int | None = None) -> None:
        """Notify, then wait for presses and replies, over and over; `rounds` bounds it for tests."""
        failures = 0
        done = 0
        while rounds is None or done < rounds:
            done += 1
            try:
                self.refresh()
                # A send that fails must not keep presses and replies waiting: poll either way.
                try:
                    self.notify()
                finally:
                    self.poll()
                failures = 0
            except (TelegramError, StoreError) as problem:
                wait = self.backoff(failures)
                failures += 1
                log.warning("%s; trying again in %s s", problem, wait)
                time.sleep(wait)
            except Exception as problem:
                wait = self.backoff(failures)
                failures += 1
                # The type only: a message could quote a request, and a request carries the token.
                log.warning("unexpected %s; trying again in %s s", type(problem).__name__, wait)
                time.sleep(wait)
