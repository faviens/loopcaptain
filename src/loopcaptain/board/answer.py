"""What the person sends a loop, wherever they send it from: the board's forms or a chat.

Both routes end in the same signed line of the loop's `inbox.jsonl`, checked the same way: the
question must be the one still asked, a choice must still be offered, a reply must not be empty
or too long, a stop is sent once and only to a loop that may still start a round.
"""

from __future__ import annotations

from loopcaptain.board.discover import Repo
from loopcaptain.protocol import store
from loopcaptain.protocol.signing import board_keys
from loopcaptain.protocol.state import LoopState
from loopcaptain.protocol.store import StoreError

MAX_REPLY_CHARS = 20_000
#: The statuses where "Stop after this round" means something: the loop may still start a round.
STOPPABLE = frozenset({"running", "sleeping", "stalled", "paused", "waiting", "idle"})
#: The statuses in which no further round comes by itself: a reply waits for the next start.
ENDED = frozenset({"done", "failed", "stopped", "capped"})
#: The statuses in which a round is under way, so a stop is read when that round ends.
UNDER_WAY = frozenset({"running", "stalled", "waiting"})
STOP_WAITING = "A stop is already waiting for the loop."
#: Said after a Stop or a Resume that nothing may be running to read: a session of a coding agent
#: reads its inbox only when a turn ends, and an idle one has no turn.
IDLE_SESSION = "An agent session that sits idle does nothing until you write to it in the agent"


def send_reply(
    repo: Repo,
    loop_id: str,
    state: LoopState | None,
    text: str = "",
    choice: str = "",
    question: str = "",
    asked_at: str = "",
) -> str:
    """Append a signed reply and say so; raise `StoreError` with the reason when nothing was sent.

    `asked_at` and `question`, when given, say which asking the person saw, by its time and by
    its id: a reply to a question that has since closed, been asked again or been replaced is
    refused rather than read as an answer to the new one. `question` may name any question that
    is open, not only the one a page shows first: a loop may ask several side by side.
    """
    asked = state.question if state else None
    if state and question:
        asked = next((one for one in state.questions if one.id == question), None)
    if asked_at and (asked is None or asked.asked.isoformat() != asked_at):
        # Drawn for another asking: the loop has asked again, or something else, since.
        raise StoreError("Nothing was sent: the loop no longer asks the question this answered.")
    if question and (asked is None or asked.id != question):
        raise StoreError("Nothing was sent: that question is no longer open.")
    picked = next((option for option in asked.options if option.id == choice), None) if asked else None
    if choice and picked is None:
        raise StoreError("Nothing was sent: that choice is no longer offered.")
    message = text.strip() or (picked.label if picked else "")
    if not message:
        raise StoreError("Nothing was sent: the reply was empty.")
    if len(message) > MAX_REPLY_CHARS:
        raise StoreError(f"Nothing was sent: over {MAX_REPLY_CHARS} characters.")
    last = state.last_round if state else None
    round_ = asked.round if asked and asked.round else (last.number if last else None)
    store.append_inbox(
        repo.path,
        loop_id,
        "reply",
        message,
        round_,
        keys=board_keys(),
        question=asked.id if asked else None,
        choice=picked.id if picked else None,
    )
    status = state.status if state else ""
    when = f"when it is started again: it is {status} now" if status in ENDED else "at its next round"
    return f"Sent. The loop reads it {when}."


def send_stop(repo: Repo, loop_id: str, state: LoopState | None) -> str:
    """Append a signed stop and say so, or say that one is waiting already; raise `StoreError`
    when none was sent: the loop starts no further round by itself, or the line cannot be written."""
    if state and state.stop_requested:
        return STOP_WAITING
    if state and state.status not in STOPPABLE:
        # Nothing would read it now, and the next start would read it and end at once.
        raise StoreError(
            f"No stop was sent: this loop is {state.status} and starts no further round by itself."
        )
    store.append_inbox(repo.path, loop_id, "stop", keys=board_keys())
    under_way = state is not None and state.status in UNDER_WAY
    then = "ends after its current round" if under_way else "reads it at its next start and runs no round"
    if state is not None and state.status == "paused":
        then = "reads it where it stands still and ends"
    session = "" if under_way else f" {IDLE_SESSION}: it takes the stop when that turn ends."
    return f"Stop sent. The loop {then}.{session}"
