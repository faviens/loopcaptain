"""Which loops need telling about, from the status the board already derives.

An alert has a key that changes only when there is something new to say: a new asking of a
question, a new round that failed or went silent. A question's key names the asking alone, not
the round or the status, so a status that changes or stays around it is no news. A channel sends
each key once.

The key names the repository by where it is (`home_of`), not by its key on the board: that one
changes when a second folder of the same name is watched, and the same news would read as new.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace

from loopcaptain.board.discover import LoopView, Repo, git_common_dir
from loopcaptain.protocol.state import LoopState, OpenQuestion, needs_person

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
    #: The key as it was written while it named the repository by its key on the board: news
    #: remembered under it was told.
    earlier_key: str = ""
    #: The loop it is about, as its key begins.
    where: str = ""

    @property
    def keys(self) -> frozenset[str]:
        return frozenset({self.key, self.earlier_key})

    @property
    def takes_reply(self) -> bool:
        """Whether a reply in words to this alert's message reaches what it is about. A step that
        needs the person, told beside open questions, has no asking of its own: a reply that names
        no question answers the one shown first."""
        asked = self.question
        return asked is not None and (not asked.needs_person or asked == self.state.question)

    @property
    def headline(self) -> str:
        return f"{self.title} {ALERT_TEXT[self.status]}"


def home_of(repo: Repo) -> str:
    """A repository by where it is, in a few characters: the `.git` its worktrees share, else its
    folder. It stays when the board shows the repository under another key."""
    return hashlib.sha256(str(git_common_dir(repo.path)).encode()).hexdigest()[:16]


def marks_of(repo: Repo, loop_id: str) -> tuple[str, str]:
    """What the keys of one loop's alerts begin with: now, and as they were written before."""
    return f"{home_of(repo)}/{loop_id}", f"{repo.key}/{loop_id}"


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
    where, earlier = marks_of(view.repo, view.loop_id)
    last = state.last_round
    round_mark = last.number if last else 0
    # A step that needs the person is told like a question without being among the asked ones.
    # The state shows it only while no question is open; it is news beside open ones too.
    step = needs_person(state.rounds, [item.entry for item in state.inbox if item.trusted])
    open_now = (*state.questions, *((step,) if step else ()))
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
                f"{earlier}:question:{question_mark(question)}",
                where,
            )
            for question in open_now
        ]
    kind = "waits" if state.status == "waiting" else state.status
    if kind not in ALERT_TEXT or (kind == "waits" and heard_since_round_began(state)):
        return []
    # A round that went silent is told once, however often it wakes and goes silent again. An end
    # is told with its time: a round tried again that ends the same way a second time is news.
    ended = last.finished.isoformat() if last and last.finished and kind in SETTLED else "-"
    what = f"{kind}:{round_mark}:{ended}"
    told = Alert(view.repo, view.loop_id, view.title, kind, f"{where}:{what}", state)
    return [replace(told, earlier_key=f"{earlier}:{what}", where=where)]


def alerts_of(views: list[LoopView]) -> list[Alert]:
    return [alert for view in views for alert in alerts_of_loop(view)]


def to_send(alerts: list[Alert], sent: frozenset[str], first_seen: frozenset[str]) -> list[Alert]:
    """The alerts not sent before. Of a loop the channel sees for the first time (`first_seen`, as
    its keys begin: every loop on the channel's first run, later a repository newly watched or a
    loop unhidden) only what waits for the person right now is news: an open question, a step
    that needs them, a round that ended on `wait`. That it failed, went silent or ended happened
    before the channel looked, and counts as told."""
    before = SETTLED | {"stalled"}
    fresh = [alert for alert in alerts if not alert.keys & sent]
    return [alert for alert in fresh if not (alert.where in first_seen and alert.status in before)]
