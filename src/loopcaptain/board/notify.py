"""The one thing the board sends off the machine: a message to the address `notify:` names.

Off until the person sets an address in the board's config. While `serve` runs, a thread of its
own reads the loops as the pages do and posts one message when a loop asks, when a question ran
out, and when a loop fails, goes quiet, reaches a cap, stops short or ends. It runs nothing and
takes nothing back: steering stays with the board's pages.

The address may be a secret, as a webhook's is. It is never logged, printed or put into an
error: a failure is named by its kind, and `masked` shows the host alone.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal, Protocol, cast
from urllib.parse import quote, unquote, urlsplit

import yaml

from loopcaptain.board.command import is_hidden
from loopcaptain.board.discover import CONFIG_ENV, CONFIG_NAMES, LoopView
from loopcaptain.board.overview import is_old
from loopcaptain.board.steer import identity, state_home, write_private
from loopcaptain.protocol.models import InboxEntry, now
from loopcaptain.protocol.state import CAP_REASONS, LoopState, OpenQuestion, cap_reached, unanswered

log = logging.getLogger("loopcaptain.notify")

#: The section of the board's config that turns this on, and the keys it takes.
SECTION = "notify"
KEYS = ("url", "format", "text", "done")
#: The file in the board's state folder that says what was sent, so nothing is sent twice.
MEMORY_FILE = "notified.json"
#: How many sent messages are remembered; the oldest go first.
MAX_REMEMBERED = 2000
#: How often the loops are read, in seconds.
INTERVAL_S = 15.0
#: How long one step of a request may take: connecting, the handshake, sending, each read.
TIMEOUT_S = 10.0
#: How long one request may take in all, however many steps the receiver stretches it over. The
#: lookup of the host's name is the one step it cannot end: the system's resolver bounds that.
DEADLINE_S = 20.0
#: The waits before each further try of a message that did not arrive; after the last it is dropped.
BACKOFF_S = (5, 20, 60, 180, 600)
#: How many messages may wait to be sent, of one loop and in all. A newer one pushes out the
#: oldest of its own loop, or where all are too many, of the loop with the most.
MAX_PENDING_PER_LOOP = 20
MAX_PENDING = 100
#: How long one pass spends sending before the rest waits for the next pass.
PASS_BUDGET_S = 30.0
#: A message fits what the common receivers show whole: a chat's message, a push service's body.
MAX_MESSAGE_CHARS = 1800
MAX_FIELD_CHARS = 600
MAX_LABEL_CHARS = 80
MAX_OPTIONS = 8
#: How much of an answer is read at most to find its status; the connection is closed after it.
ANSWER_BYTES = 4096
STATUS_LINE = re.compile(rb"HTTP/\d\.\d (\d{3})(?: .*)?")
#: What a chat reads as a call to everyone in a channel.
MENTIONS = re.compile(r"@(?=everyone|here|channel|all)", re.IGNORECASE)
#: Answers that a later try may cure: the receiver was busy or asked to wait.
RETRIED_ANSWERS = frozenset({408, 425, 429})
#: The statuses that are news, and whether the person is told.
STATUSES = frozenset({"failed", "stalled", "capped", "stopped", "done"})

Format = Literal["text", "json"]
Text = Literal["full", "minimal"]


class NotifyError(Exception):
    """Why a setting is refused or a message did not arrive, as a kind of failure in words. Its
    text never holds the address. `retry`: a later try may arrive."""

    def __init__(self, kind: str, *, retry: bool = True) -> None:
        super().__init__(kind)
        self.retry = retry


@dataclass(frozen=True)
class Settings:
    """The `notify:` section. `format`: the message as the body, or as `{"text": ...}`. `text`:
    `minimal` leaves out every word a loop wrote. `done`: whether the end of a loop is sent."""

    url: str = field(repr=False)
    format: Format = "text"
    text: Text = "full"
    done: bool = True


def is_this_machine(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def checked_address(url: object) -> str:
    """The address as it may be asked: http or https, https for every host but this machine."""
    if not isinstance(url, str) or not url.strip():
        raise NotifyError("`notify` must be a mapping with `url`, the address to send to", retry=False)
    url = url.strip()
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise NotifyError("`url` is no web address", retry=False) from None
    if parts.scheme not in ("http", "https"):
        raise NotifyError("only http and https addresses are taken", retry=False)
    if not host:
        raise NotifyError("`url` names no host", retry=False)
    if "@" in parts.path + parts.query + parts.fragment:
        # `https://secret#x@host/` reads as a password to one reader and as the host to another,
        # and the host is the part that is shown.
        raise NotifyError(
            "`url` holds an `@` after its host; write that one as %40, "
            "and a name and password before the host percent-encoded",
            retry=False,
        )
    if not url.isascii() or any(char.isspace() or not char.isprintable() for char in url):
        raise NotifyError(
            "`url` holds a character no address may hold; write it percent-encoded", retry=False
        )
    if parts.scheme == "http" and not is_this_machine(host):
        raise NotifyError("`url` must be https, unless it is this machine (127.0.0.1)", retry=False)
    return url


def set_aside(cwd: Path | None = None, section: str = SECTION) -> Path | None:
    """The config of the working folder that holds a `notify:` key, or another `section` that is
    not read from there (`own_config` says why); None where no such file is in use or it has no
    such key."""
    if os.environ.get(CONFIG_ENV):
        return None
    for name in CONFIG_NAMES:
        path = (cwd or Path.cwd()) / name
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and section in data:
            return path
    return None


def read_settings(source: Path | None) -> Settings | None:
    """The `notify:` section of the person's own config file; None where there is none.

    Read from the file itself, apart from the lists of repositories: a board whose setting is
    refused still shows every loop. Raises `NotifyError` naming what is wrong, never the address.
    """
    if source is None:
        return None
    try:
        data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        # The parser's own words quote the line it stopped at, which may be the address.
        raise NotifyError("the config file cannot be read", retry=False) from None
    section = data.get(SECTION) if isinstance(data, dict) else None
    if section is None:
        return None
    if not isinstance(section, dict) or "url" not in section:
        raise NotifyError("`notify` must be a mapping with `url`, the address to send to", retry=False)
    for key in section:
        if key not in KEYS:
            named = f" `{key}`" if isinstance(key, str) and key.isidentifier() else ""
            raise NotifyError(f"unknown key{named}; `notify` takes {', '.join(KEYS)}", retry=False)
    url = checked_address(section["url"])
    shape, text, done = section.get("format", "text"), section.get("text", "full"), section.get("done", True)
    if shape not in ("text", "json"):
        raise NotifyError("`format` is text or json", retry=False)
    if text not in ("full", "minimal"):
        raise NotifyError("`text` is full or minimal", retry=False)
    if not isinstance(done, bool):
        raise NotifyError("`done` is true or false", retry=False)
    return Settings(url, cast(Format, shape), cast(Text, text), done)


def masked(url: str) -> str:
    """An address as it may be shown: its scheme and host. The path and the query are the secret."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return "…"
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}{f':{port}' if port else ''}/…"


# The request


class Wire(Protocol):
    """The connection as a request uses it: what a socket gives, and nothing above it."""

    def settimeout(self, value: float | None, /) -> None: ...
    def sendall(self, data: bytes, /) -> None: ...
    def recv(self, amount: int, /) -> bytes: ...
    def close(self) -> None: ...


#: Opens the connection: scheme, host, port, and the moment on the monotonic clock by which the
#: request must be over.
Connect = Callable[[str, str, int, float], Wire]


def step(until: float) -> float:
    """How long the next step of a request may take: a step's own limit, or what is left of the
    request's. Raises `TimeoutError` once nothing is left."""
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return min(TIMEOUT_S, left)


def open_connection(scheme: str, host: str, port: int, until: float) -> socket.socket:
    """A socket connected to the host, for https with the certificate checked against the system's
    authorities and the host's name. It reads no proxy setting. Looking the name up is the one
    step without a limit of its own: the system's resolver sets it."""
    wire, problem = None, OSError()
    for family, kind, protocol, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        candidate = socket.socket(family, kind, protocol)
        try:
            candidate.settimeout(step(until))
            candidate.connect(address)
        except OSError as error:
            candidate.close()
            problem = error
            continue
        wire = candidate
        break
    if wire is None:
        raise problem
    if scheme != "https":
        return wire
    try:
        wire.settimeout(step(until))  # the handshake as a whole
        return ssl.create_default_context().wrap_socket(wire, server_hostname=host)
    except Exception:
        wire.close()
        raise


def read_status(wire: Wire, until: float) -> int:
    """The status of the answer, from its first line. Nothing after that line is waited for: the
    receiver has said whether it took the message, and a body that comes slowly, or never ends on
    a connection kept open, changes nothing about that. Raises `ValueError` for an answer that
    is no HTTP."""
    held = b""
    while True:
        line, ended, _ = held.partition(b"\n")
        found = STATUS_LINE.fullmatch(line.rstrip(b"\r")) if ended else None
        if ended and found is None:
            raise ValueError
        if found is not None and not found[1].startswith(b"1"):
            return int(found[1])
        # An interim answer (100 Continue): the one that counts follows the empty line after it.
        block = re.search(rb"\n\r?\n", held) if found is not None else None
        if block is not None:
            held = held[block.end() :]
            continue
        if len(held) > ANSWER_BYTES:
            raise ValueError
        wire.settimeout(step(until))
        more = wire.recv(ANSWER_BYTES)
        if not more:
            raise ValueError
        held += more


def body_of(settings: Settings, text: str) -> tuple[bytes, str]:
    """The message as the receiver takes it, and its content type. `text`: the message is the
    body, as a push service reads a topic's address. `json`: an object with the message as
    `text`, as the incoming webhooks of chat services read theirs."""
    if settings.format == "json":
        return json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"), "application/json"
    return text.encode("utf-8"), "text/plain; charset=utf-8"


def post(settings: Settings, text: str, connect: Connect = open_connection) -> None:
    """One POST of one message. Raises `NotifyError` with the kind of failure and nothing else; no
    redirect is followed, and whatever the connection raised is left out, since its words may
    hold the address.

    The request is written and its answer read here, on a socket, one step at a time: before
    each step the socket's timeout is set to what is left of `DEADLINE_S`, so a receiver that
    sends a byte every few seconds ends the request at the deadline, in this thread."""
    parts = urlsplit(checked_address(settings.url))
    body, content_type = body_of(settings, text)
    host = parts.hostname or ""
    named = f"[{host}]" if ":" in host else host
    lines = [
        f"POST {parts.path or '/'}{f'?{parts.query}' if parts.query else ''} HTTP/1.1",
        f"Host: {named}{f':{parts.port}' if parts.port else ''}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "User-Agent: loopcaptain",
        "Connection: close",
    ]
    if parts.username is not None:
        secret = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
        lines.append(f"Authorization: Basic {base64.b64encode(secret).decode('ascii')}")
    until = time.monotonic() + DEADLINE_S
    wire: Wire | None = None
    try:
        request = "\r\n".join([*lines, "", ""]).encode("ascii") + body
        wire = connect(parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80), until)
        wire.settimeout(step(until))  # for the request as a whole
        wire.sendall(request)
        status = read_status(wire, until)
    except TimeoutError:
        raise NotifyError("the receiver timed out") from None
    except ssl.SSLCertVerificationError:
        raise NotifyError("the receiver's certificate was not accepted", retry=False) from None
    except OSError:
        raise NotifyError("the receiver could not be reached") from None
    except ValueError:
        raise NotifyError("the receiver gave no answer that can be read") from None
    except Exception as error:
        raise NotifyError(f"the request failed ({type(error).__name__})") from None
    finally:
        if wire is not None:
            with contextlib.suppress(Exception):
                wire.close()
    if 200 <= status < 300:
        return
    if 300 <= status < 400:
        raise NotifyError(
            f"the receiver answered with a redirect, which is not followed (HTTP {status})", retry=False
        )
    if status >= 500 or status in RETRIED_ANSWERS:
        raise NotifyError(f"the receiver is busy or broken (HTTP {status})")
    raise NotifyError(f"the receiver refused it (HTTP {status})", retry=False)


# The words


def clean(text: str, limit: int = MAX_FIELD_CHARS) -> str:
    """A loop's words as one line a lock screen shows: no character that does not show, one blank
    between words, cut at `limit`."""
    spaced = "".join(" " if char.isspace() or unicodedata.category(char) == "Cc" else char for char in text)
    line = " ".join("".join(char for char in spaced if not is_hidden(char)).split())
    return line if len(line) <= limit else f"{line[: limit - 1]}…"


def inert(text: str) -> str:
    """Words for the webhook of a chat, which reads the `text` it is given as markup: the three
    characters its links and mentions are written with are escaped as such receivers ask, and a
    call to everyone (`MENTIONS`) is broken by a blank that does not show. That is all: an
    address a loop writes, bare or as a Markdown link, goes out as written, and a chat that
    makes addresses clickable makes that one clickable."""
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return MENTIONS.sub("@\u200b", escaped)


def loop_address(base: str, view: LoopView) -> str:
    return f"{base}/loop/{quote(view.repo.key, safe='')}/{quote(view.loop_id, safe='')}"


def composed(settings: Settings, base: str, view: LoopView, happened: str, details: list[str]) -> str:
    """One message: which loop in which repository and what happened, the details, the loop's
    page. `minimal` names the loop by its id and leaves out everything the loop wrote."""
    minimal = settings.text == "minimal"
    name = view.loop_id if minimal else clean(view.title, MAX_LABEL_CHARS)
    lines = [
        f"{name} in {view.repo.key} {happened}",
        *([] if minimal else [line for line in details if line]),
    ]
    address = loop_address(base, view)
    room = MAX_MESSAGE_CHARS - len(address) - 1
    text = "\n".join(lines) if settings.format == "text" else inert("\n".join(lines))
    return f"{text if len(text) <= room else f'{text[: room - 1]}…'}\n{address}"


def moment(when: datetime, at: datetime) -> str:
    return f"{when:%H:%M} UTC" if when.date() == at.date() else f"{when:%Y-%m-%d %H:%M} UTC"


def question_details(question: OpenQuestion, at: datetime) -> list[str]:
    """A question's text, the answers it offers, and what the loop does without one, by when."""
    labels = [clean(option.label, MAX_LABEL_CHARS) for option in question.options[:MAX_OPTIONS]]
    more = len(question.options) - len(labels)
    options = f"Options: {' / '.join(labels)}{f' and {more} more' if more else ''}" if labels else ""
    default = clean(question.default_text, MAX_LABEL_CHARS)
    deadline = question.gives_up
    try:
        by = f"at {moment(deadline.astimezone(at.tzinfo), at)}" if deadline else ""
    except (OverflowError, ValueError):
        by = ""  # a time past the last year a date can name: the question is told without it
    if default:
        without = f"Without an answer: {default}{f', {by}' if by else ''}"
    else:
        without = f"It waits until {by.removeprefix('at ')}" if by else ""
    return [clean(question.text), options, without]


def stop_reason(state: LoopState) -> str | None:
    """Why the loop stands where it stands, in the loop's own word: of its end, else of its last round."""
    if state.ended is not None:
        return state.ended.stop_reason
    return state.last_round.stop_reason if state.last_round else None


def stopped_by_the_person(state: LoopState) -> bool:
    """Whether a stopped loop stopped because the person said so: it says `person`, or it gives no
    reason and a stop from the board came in since its last round began."""
    reason = stop_reason(state)
    if reason is not None:
        return reason == "person"
    began = state.last_round.started if state.last_round else None
    return any(
        item.trusted and item.entry.kind == "stop" and (began is None or item.entry.ts >= began)
        for item in state.inbox
    )


def status_news(state: LoopState, settings: Settings) -> tuple[str, list[str]] | None:
    """What a status reads as in a message, and the loop's own words on it; None where the status
    is no news (the person's own stop, an end the setting leaves out, a loop that just runs)."""
    last = state.last_round
    number = last.number if last else 0
    summary = clean((state.ended.summary if state.ended else "") or (last.summary if last else ""))
    if state.status == "failed":
        return (f"failed in round {number}" if number else "failed"), [summary]
    if state.status == "stalled":
        went = f"went quiet in round {number} (stalled)" if number else "went quiet (stalled)"
        return went, [f"Last line: {clean(state.last_line, MAX_LABEL_CHARS)}" if state.last_line else ""]
    if state.status == "capped":
        reason = stop_reason(state)
        which = (
            reason.replace("_", " ") if reason in CAP_REASONS else cap_reached(state.manifest, state.rounds)
        )
        return f"reached a cap{f': {which}' if which else ''}", [summary]
    if state.status == "stopped" and not stopped_by_the_person(state):
        reason = stop_reason(state)
        return f"stopped short of its goal{f': {reason.replace("_", " ")}' if reason else ''}", [summary]
    if state.status == "done" and settings.done:
        count = len(state.rounds)
        return f"is done after {count} round{'' if count == 1 else 's'}", [summary]
    return None


def status_mark(state: LoopState) -> str:
    """What makes one failure, one stall, one end a thing of its own: the status and the round, and
    for an end the moment it was written. A stall is one per round, however often the loop wakes
    and goes quiet again in it."""
    last = state.last_round
    number = last.number if last else 0
    if state.status == "stalled":
        return f"stalled|{number}"
    written = state.ended.ts if state.ended else (last.finished or last.started) if last else None
    return f"{state.status}|{number}|{written.isoformat() if written else ''}"


def question_mark(question: OpenQuestion) -> str:
    """One asking: a question asked again under its id, at another time, is another."""
    return f"{question.id or ''}|{question.asked.isoformat()}"


def open_now(state: LoopState) -> dict[str, OpenQuestion]:
    """Every question that waits for the person now: all the loop asked, and a step that needs them."""
    asked = list(state.questions)
    if state.question is not None and state.question not in asked:
        asked.append(state.question)
    return {question_mark(question): question for question in asked}


def answered(
    question: OpenQuestion, stood: list[OpenQuestion], replies: list[InboxEntry], deadline: datetime
) -> bool:
    """Whether one of `replies` answered the question before its deadline: then it did not run
    out. `stood`: the questions that waited beside it, in the order asked. Which of them a reply
    answers is decided as the board's pages decide it, so one reply settles one question."""
    in_time = [reply for reply in replies if reply.ts <= deadline]
    return not any(still is question for still in unanswered(stood, in_time))


def closed_in_time(question: OpenQuestion, state: LoopState, deadline: datetime) -> bool:
    """Whether the loop itself ended this asking before its deadline, as answered elsewhere or
    withdrawn: then it did not run out. `superseded` is the loop's own word for having gone on
    with the default, which is what running out is."""
    return any(
        (closed.id, closed.asked) == (question.id, question.asked)
        and closed.closed <= deadline
        and closed.reason != "superseded"
        for closed in state.closed_questions
    )


def sample_text() -> str:
    return (
        "Loopcaptain test message\n"
        "A loop that asks, fails, goes quiet, reaches a cap, stops short or ends is told here, "
        "with its question and the address of its page on the board."
    )


# What was sent


class Memory:
    """Which messages were sent, in a file of the board's state folder: private, written whole,
    bounded. A key is kept as a digest, so the file names no repository and no loop."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.dirty = False
        self.sent: dict[str, str] = {}
        self.unreadable = False
        self.reload()

    def reload(self) -> None:
        """Take in what the file holds now, beside what is held here: another board over the same
        state folder may have sent since. Between this and a send lies a moment in which both
        boards may still send the same message."""
        try:
            held = json.loads(self.path.read_text(encoding="utf-8"))["sent"]
            self.sent = {**{str(key): str(value) for key, value in dict(held).items()}, **self.sent}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            if not self.unreadable:
                log.warning("%s cannot be read; what was sent before is forgotten", self.path.name)
            self.unreadable = True

    @staticmethod
    def digest(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:24]

    def has(self, key: str) -> bool:
        return self.digest(key) in self.sent

    def add(self, key: str, at: datetime) -> None:
        self.sent[self.digest(key)] = at.isoformat()
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.reload()  # so that a second board's record is kept, not written over
        newest = sorted(self.sent.items(), key=lambda pair: pair[1])[-MAX_REMEMBERED:]
        self.sent = dict(newest)
        try:
            write_private(self.path, json.dumps({"sent": self.sent}, indent=0) + "\n")
            self.dirty = False
        except OSError as error:
            log.warning("%s cannot be written: %s", self.path.name, error.strerror or type(error).__name__)


#: What a message says at the moment it is sent, under the setting as it stands then: what
#: happened and the details, or None where the setting no longer wants it told.
News = Callable[[Settings, datetime], tuple[str, list[str]] | None]


def asking(question: OpenQuestion, settings: Settings, at: datetime) -> tuple[str, list[str]]:
    return ("needs you" if question.needs_person else "asks you"), question_details(question, at)


def run_out(question: OpenQuestion, settings: Settings, at: datetime) -> tuple[str, list[str]]:
    took = clean(question.default_text, MAX_LABEL_CHARS)
    return "went on without your answer", [clean(question.text), f"It took: {took}" if took else ""]


@dataclass
class Pending:
    """A message on its way: which loop it is about and what it says, put into words when it is
    sent, how often it was tried and when it is tried next. `question`: the asking it tells of,
    as `question_mark` names it; such a message is worth sending only while that question is open."""

    key: str
    loop: str
    view: LoopView
    news: News
    due: datetime
    question: str = ""
    tries: int = 0


class Notifier:
    """Reads the loops every few seconds and sends what is news, in a thread of its own.

    `views`: every loop as the board's pages show it at a moment, the processes the board started
    and the hidden loops included. `settings`: the `notify:` section as it stands now, read at
    every pass, so the person sets or removes the address without a restart.

    What it holds back: everything that had happened when a loop was first seen (a board that
    starts reports no old failure), a hidden loop, a loop that stalled or failed weeks ago, the
    person's own stop. An open question is always the person's to answer, so one that is open at
    the start is sent unless the memory says it was.
    """

    def __init__(
        self,
        views: Callable[[datetime], list[LoopView]],
        settings: Callable[[], Settings | None],
        send: Callable[[Settings, str], None] | None = None,
        *,
        base: str,
        memory: Path | None = None,
        clock: Callable[[], datetime] = now,
        interval: float = INTERVAL_S,
    ) -> None:
        self.views = views
        self.settings = settings
        self.send = send
        self.base = base.rstrip("/")
        self.memory_path = memory
        self.clock = clock
        self.interval = interval
        self.memory: Memory | None = None
        #: Per loop seen in this run, the questions that were open at the last pass.
        self.known: dict[str, dict[str, OpenQuestion]] = {}
        #: Per loop seen in this run, the status it was last seen in, as `status_mark` names it.
        self.marks: dict[str, str] = {}
        #: Per loop seen in this run, the answers of the person that were there at the last pass.
        self.replies: dict[str, frozenset[str]] = {}
        self.pending: dict[str, Pending] = {}
        self.problem = ""
        #: The loops a pass could not look at, each said once.
        self.unread: set[str] = set()
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        self.stopped.clear()
        self.thread = threading.Thread(target=self.run, name="loopcaptain-notify", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """End the thread: at most the one request under way is waited for."""
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(timeout=DEADLINE_S + 5)
        if self.pending:
            log.warning("%d message(s) were not delivered when the board stopped", len(self.pending))

    def run(self) -> None:
        """Pass after pass until stopped. Nothing a pass raises ends the thread: its kind is
        said, never its words, which may hold the address, and the next pass goes on."""
        while True:
            try:
                self.pass_once()
            except Exception as error:
                self.trouble(f"a pass failed ({type(error).__name__})")
            if self.stopped.wait(self.interval):
                return

    def trouble(self, problem: str) -> None:
        """Say a standing problem once, not at every pass."""
        if problem != self.problem:
            log.warning("nothing is sent: %s", problem)
        self.problem = problem

    def pass_once(self) -> None:
        """One look at every loop and one try of every message that is due. Never raises: the
        thread outlives a config that cannot be read and a loop that cannot be folded."""
        try:
            settings = self.settings()
        except NotifyError as error:
            self.trouble(f"the `notify:` setting is refused: {error}")
            return
        except Exception as error:
            self.trouble(f"the config cannot be read ({type(error).__name__})")
            return
        if settings is None:
            # Off: nothing is read, written or sent. Set later, it starts as a board that starts.
            self.known, self.marks, self.replies, self.pending, self.problem = {}, {}, {}, {}, ""
            return
        at = self.clock()
        try:
            views = self.views(at)
            if self.memory is None:
                self.memory = Memory(self.memory_path or state_home() / MEMORY_FILE)
            else:
                self.memory.reload()
        except Exception as error:
            # Its words may quote the config, and with it the address: only its kind is said.
            self.trouble(f"the watched loops cannot be read ({type(error).__name__})")
            return
        self.problem = ""
        for view in views:
            where = f"{view.loop_id} in {view.repo.key}"
            try:
                self.look(view, settings, at, self.memory)
                self.unread.discard(where)
            except Exception as error:
                # One loop's fault holds back no other loop. Its kind alone is said, and once.
                if where not in self.unread:
                    log.warning("%s cannot be looked at (%s)", where, type(error).__name__)
                self.unread.add(where)
        self.deliver(settings, at, self.memory)
        self.memory.save()

    def look(self, view: LoopView, settings: Settings, at: datetime, memory: Memory) -> None:
        """Queue what is news about one loop since the last pass."""
        state = view.state
        if state is None:
            return
        loop = f"{identity(view.repo)}\0{view.loop_id}"
        first = loop not in self.known
        told = not view.hidden and not is_old(view, at)
        before = self.known.get(loop, {})
        opened = open_now(state)
        # The replies that came since the last pass: an earlier one settled an earlier question.
        trusted = [item.entry for item in state.inbox if item.trusted]
        replies = [entry for entry in trusted if entry.id not in self.replies.get(loop, frozenset())]
        stood = [question for question in before.values() if not question.needs_person]
        # A message still waiting for another try is let go where it would be told too late: its
        # question was answered or withdrawn, or the person hid the loop. It is not marked as sent.
        for waiting in [message for message in self.pending.values() if message.loop == loop]:
            if not told or (waiting.question and waiting.question not in opened):
                del self.pending[waiting.key]
        for mark, question in opened.items():
            key = f"asked\0{loop}\0{mark}"
            if told and mark not in before and not memory.has(key):
                self.queue(Pending(key, loop, view, partial(asking, question), at, question=mark))
        for mark, question in before.items():
            deadline = question.gives_up
            if mark in opened or deadline is None or at <= deadline:
                continue
            if answered(question, stood, replies, deadline) or closed_in_time(question, state, deadline):
                continue
            key = f"ran out\0{loop}\0{mark}"
            if told and not memory.has(key):
                self.queue(Pending(key, loop, view, partial(run_out, question), at))
        # Taken as seen only now that it is queued: a fault above leaves it for the next pass. Of a
        # loop the person is not told about, nothing counts as seen: shown again, its open
        # questions are still theirs to answer.
        self.known[loop] = opened if told else {}
        self.replies[loop] = frozenset(entry.id for entry in trusted)
        mark = status_mark(state) if state.status in STATUSES else ""
        key = f"status\0{loop}\0{mark}"
        # News is a status other than the one at the last pass, not yet sent or on its way.
        if mark and mark != self.marks.get(loop) and not memory.has(key) and key not in self.pending:
            news = status_news(state, settings)
            if first or not told or news is None:
                memory.add(key, at)  # seen, and not to be told later: after a restart, say
            else:
                self.queue(Pending(key, loop, view, lambda settings, at: status_news(state, settings), at))
        self.marks[loop] = mark

    def queue(self, message: Pending) -> None:
        if message.key in self.pending:
            return
        waiting = Counter(item.loop for item in self.pending.values())
        crowded = waiting.most_common(1)[0][0] if len(self.pending) >= MAX_PENDING else ""
        if waiting[message.loop] >= MAX_PENDING_PER_LOOP:
            crowded = message.loop
        if crowded:
            # A loop at its own limit takes the place of its own oldest message. Where the total
            # is reached first (five loops at 20 each and a sixth that asks), the loop with the
            # most waiting gives way, which is another loop's message. What gives way was not
            # sent, so it is not remembered as sent.
            oldest = next(item for item in self.pending.values() if item.loop == crowded)
            log.warning("a message was let go unsent: too many messages wait")
            del self.pending[oldest.key]
        self.pending[message.key] = message

    def drop(self, message: Pending, why: str, at: datetime) -> None:
        log.warning("a message was dropped after %d tries: %s", message.tries, why)
        del self.pending[message.key]
        if self.memory is not None:
            self.memory.add(message.key, at)

    def deliver(self, settings: Settings, at: datetime, memory: Memory) -> None:
        """Try every message that is due, each once: one that fails waits for its next try and the
        others go on. A pass sends for a bounded time, so a receiver that hangs holds nothing else."""
        send = self.send or post
        began = time.monotonic()
        for message in [item for item in self.pending.values() if item.due <= at]:
            if self.stopped.is_set() or time.monotonic() - began > PASS_BUDGET_S:
                return
            if memory.has(message.key):
                del self.pending[message.key]  # a second board over the same state folder sent it
                continue
            try:
                # Put into words now, not when it happened: under the setting as it stands.
                news = message.news(settings, at)
                text = composed(settings, self.base, message.view, *news) if news else ""
            except Exception as error:
                log.warning("a message was let go: it cannot be put into words (%s)", type(error).__name__)
                text = ""
            if not text:
                del self.pending[message.key]
                continue
            message.tries += 1
            try:
                send(settings, text)
            except Exception as error:
                # Whatever a send raises, the others go on. Only a `NotifyError` is in words that
                # leave the address out; of anything else the kind alone is said.
                refused = isinstance(error, NotifyError) and not error.retry
                told = isinstance(error, NotifyError)
                why = str(error) if told else f"the send failed ({type(error).__name__})"
                if refused or message.tries > len(BACKOFF_S):
                    self.drop(message, why, at)
                else:
                    message.due = at + timedelta(seconds=BACKOFF_S[message.tries - 1])
                    log.info("a message did not arrive and is tried again: %s", why)
                continue
            del self.pending[message.key]
            memory.add(message.key, at)
            # Written now, not at the end of the pass: a board ended in the middle of one would
            # otherwise send this message again at its next start.
            memory.save()
