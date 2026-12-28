"""Which loops need telling about, from the status the board already derives.

An alert has a key that changes only when there is something new to say: a new asking of a
question, a new round that failed or went silent. A question's key names the asking alone, not
the round or the status, so a status that changes or stays around it is no news. A channel sends
each key once.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from loopcaptain.board.discover import LoopView, Repo
from loopcaptain.protocol.state import LoopState, OpenQuestion

#: The statuses worth a message, in words for the message.
ALERT_TEXT: dict[str, str] = {
    "waiting": "needs your answer",
    "waits": "waits for you",
    "asks": "asks you something",
    "failed": "failed",
    "stalled": "has gone silent",
    "capped": "reached a cap",
    "done": "is done",
    "stopped": "stopped",
}
#: Statuses that end a loop: the first run of a channel records them without sending.
SETTLED = frozenset({"done", "stopped", "capped", "failed"})
#: An open question, whether the loop stands still for it ("waiting") or asked in passing ("asks").
ASKING = frozenset({"waiting", "asks"})


@dataclass(frozen=True)
class Alert:
    repo: Repo
    loop_id: str
    title: str
    status: str
    key: str
    state: LoopState

    @property
    def question(self) -> OpenQuestion | None:
        return self.state.question if self.status in ASKING else None

    @property
    def headline(self) -> str:
        return f"{self.title} {ALERT_TEXT[self.status]}"


def question_mark(question: OpenQuestion | None) -> str:
    """What tells one asking from another: a question asked again under its id is news again."""
    if question is None:
        return "-"
    name = question.id or hashlib.sha256(question.text.encode()).hexdigest()[:12]
    return f"{name}@{question.asked.isoformat()}"


def heard_since_round_began(state: LoopState) -> bool:
    """Whether the person has replied since the last round began: a loop that then still waits has
    their word and is no news."""
    began = state.last_round.started if state.last_round else None
    return any(
        item.trusted and item.entry.kind == "reply" and (began is None or item.entry.ts >= began)
        for item in state.inbox
    )


def alert_of(view: LoopView) -> Alert | None:
    state = view.state
    if state is None:
        return None
    where = f"{view.repo.key}/{view.loop_id}"
    last = state.last_round
    round_mark = last.number if last else 0
    if state.question is not None and state.status not in SETTLED:
        # One asking is one message, whether the loop then stands still for it or not, and
        # whatever round it has reached since.
        kind = "waiting" if state.status == "waiting" else "asks"
        key = f"{where}:question:{question_mark(state.question)}"
        return Alert(view.repo, view.loop_id, view.title, kind, key, state)
    kind = "waits" if state.status == "waiting" else state.status
    if kind not in ALERT_TEXT or (kind == "waits" and heard_since_round_began(state)):
        return None
    # A round that went silent is told once, however often it wakes and goes silent again. An end
    # is told with its time: a round tried again that ends the same way a second time is news.
    ended = last.finished.isoformat() if last and last.finished and kind in SETTLED else "-"
    return Alert(view.repo, view.loop_id, view.title, kind, f"{where}:{kind}:{round_mark}:{ended}", state)


def alerts_of(views: list[LoopView]) -> list[Alert]:
    return [alert for alert in map(alert_of, views) if alert is not None]


def to_send(alerts: list[Alert], sent: frozenset[str], first_run: bool) -> list[Alert]:
    """The alerts not sent before. On a channel's first run, only a loop that waits for an answer is
    news; a loop that ended last week is not."""
    fresh = [alert for alert in alerts if alert.key not in sent]
    return [alert for alert in fresh if not (first_run and alert.status in SETTLED)]
