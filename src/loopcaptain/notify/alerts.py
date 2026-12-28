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
#: Statuses that end a loop.
SETTLED = frozenset({"done", "stopped", "capped", "failed"})


@dataclass(frozen=True)
class Alert:
    repo: Repo
    loop_id: str
    title: str
    status: str
    key: str
    state: LoopState
    #: The open question this alert is about; None for news of the loop's status.
    question: OpenQuestion | None = None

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


def alerts_of_loop(view: LoopView) -> list[Alert]:
    """What there is to tell about one loop now: each open question, else where the loop stands."""
    state = view.state
    if state is None:
        return []
    where = f"{view.repo.key}/{view.loop_id}"
    last = state.last_round
    round_mark = last.number if last else 0
    # A step that needs the person is shown as a question without being among the asked ones.
    open_now = state.questions or ((state.question,) if state.question else ())
    if open_now and state.status not in SETTLED:
        # One asking is one message, whether the loop then stands still for it or not, and
        # whatever round it has reached since. Each open question has its own, as the loop may
        # ask several side by side.
        return [
            Alert(
                view.repo,
                view.loop_id,
                view.title,
                "waiting" if state.status == "waiting" and question == state.question else "asks",
                f"{where}:question:{question_mark(question)}",
                state,
                question,
            )
            for question in open_now
        ]
    kind = "waits" if state.status == "waiting" else state.status
    if kind not in ALERT_TEXT or (kind == "waits" and heard_since_round_began(state)):
        return []
    # A round that went silent is told once, however often it wakes and goes silent again. An end
    # is told with its time: a round tried again that ends the same way a second time is news.
    ended = last.finished.isoformat() if last and last.finished and kind in SETTLED else "-"
    return [Alert(view.repo, view.loop_id, view.title, kind, f"{where}:{kind}:{round_mark}:{ended}", state)]


def alerts_of(views: list[LoopView]) -> list[Alert]:
    return [alert for view in views for alert in alerts_of_loop(view)]


def to_send(alerts: list[Alert], sent: frozenset[str], first_run: bool) -> list[Alert]:
    """The alerts not sent before. On a channel's first run only the questions open right now are
    news: a loop that failed, went silent or ended before the channel existed is not, and counts
    as told."""
    fresh = [alert for alert in alerts if alert.key not in sent]
    return [alert for alert in fresh if not (first_run and alert.question is None)]
