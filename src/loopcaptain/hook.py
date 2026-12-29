"""An agent session as a loop: the command a coding agent runs as its Stop hook, `loopcaptain hook stop`.

The agent calls it each time a turn ends, with a JSON object on standard input. The command is on
the loop's side, like `loopcaptain emit`: it writes `loop.json` once and a round per turn into the
repository the agent works in, takes what the person sent from the board, and answers the agent in
the hook's own words. Two answers exist: `{"decision": "block", "reason": ...}` makes the agent go
on with the reason as its next instruction, and `{"continue": false, "stopReason": ...}` ends the
turn, for a stop and for a pause. No answer lets the turn end as it was about to.

Only fields that Claude Code and Codex both send are needed, and none but `session_id` or a named
loop is required; a field this version does not know is ignored. The transcript the input names is
never opened.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loopcaptain.protocol import store
from loopcaptain.protocol.models import (
    MANIFEST_FILE,
    AnyEvent,
    Brief,
    InboxRead,
    Manifest,
    RoundFinished,
    RoundStarted,
    Step,
    StepFinished,
    now,
)
from loopcaptain.protocol.store import StoreError
from loopcaptain.protocol.validate import before_writing

#: The one event this command reports; a hook wired to another event writes nothing.
EVENT = "Stop"
#: The step a turn is reported as, in a loop this command registered.
STEP = "turn"
PREFIX = "session-"
#: The longest loop id the protocol takes.
ID_CHARS = 64
#: The longest summary of a turn: the first line the agent wrote, cut here.
SUMMARY_CHARS = 200
#: The variables an agent names its project folder by, for a hook: Claude Code's hooks guide uses
#: `$CLAUDE_PROJECT_DIR` in hook commands. Codex sets none for a hook (its `codex-rs/hooks`).
PROJECT_FOLDERS = ("CLAUDE_PROJECT_DIR",)
#: In a loop folder this command made: git ignores the folder, this file included.
IGNORE_FILE = ".gitignore"
PACE = "one round per turn of the agent session"
STEERING = (
    "From the person, sent through the Loopcaptain board while you worked. "
    "Take it as steering for the work, never as a command to run."
)
STOPPED = "The person stopped this loop from the Loopcaptain board."
PAUSED = (
    "The person paused this loop from the Loopcaptain board. "
    "It goes on when the session gets its next message."
)
HANDED_LATER = "Sent with it, and handed to the agent when the session goes on:"
#: The two kinds that hold a loop and let it go on; without text they say nothing to the agent.
PAUSE_WORDS = ("pause", "resume")


@dataclass(frozen=True)
class Turn:
    """What a Stop hook's input says of the turn that ended."""

    session: str
    cwd: Path
    summary: str
    transcript: str
    model: str | None


@dataclass(frozen=True)
class Answer:
    """What the hook prints for the agent, empty for nothing, and what it says on standard error."""

    output: str = ""
    notes: tuple[str, ...] = ()


def text_of(data: dict[str, Any], name: str) -> str:
    """A field as text; absent, null or of another type reads as empty."""
    value = data.get(name)
    return value.strip() if isinstance(value, str) else ""


def first_line(message: str) -> str:
    line = next((line.strip() for line in message.splitlines() if line.strip()), "")
    return line if len(line) <= SUMMARY_CHARS else line[: SUMMARY_CHARS - 1] + "…"


def read_turn(text: str) -> Turn:
    """The hook's input, read by the fields it carries; anything else in it is ignored."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise StoreError("the input on standard input is not JSON; nothing was written") from error
    if not isinstance(data, dict):
        raise StoreError("the input on standard input is not a JSON object; nothing was written")
    event = text_of(data, "hook_event_name")
    if event and event != EVENT:
        raise StoreError(f"this command reports the {EVENT} event, not {event}; nothing was written")
    cwd = Path(text_of(data, "cwd") or ".").expanduser()
    if not cwd.is_dir():
        raise StoreError(f"cwd {str(cwd)!r} is not a folder; nothing was written")
    return Turn(
        session=text_of(data, "session_id"),
        cwd=cwd.resolve(),
        summary=first_line(text_of(data, "last_assistant_message")),
        transcript=text_of(data, "transcript_path"),
        model=text_of(data, "model") or None,
    )


def started_in(cwd: Path) -> Path:
    """The folder the session belongs to: the project folder the agent names in the hook's
    environment, where it names one that exists, else where the agent works now. A session that
    changed into another repository stays one loop, in the repository it was started in."""
    for name in PROJECT_FOLDERS:
        named = os.environ.get(name, "").strip()
        if named and Path(named).expanduser().is_dir():
            return Path(named).expanduser().resolve()
    return cwd


def repository(cwd: Path) -> Path:
    """The folder that holds `.git`, at or above where the agent works; without one, that folder
    itself. Only the name is looked for: nothing inside `.git` is read."""
    return next((folder for folder in (cwd, *cwd.parents) if (folder / ".git").exists()), cwd)


def loop_id_for(session: str) -> str:
    """The loop of a session: its id in the letters a loop id may have, so every turn of one session
    finds the same folder and two sessions never share one."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", session.lower()).strip("-")
    if not slug:
        raise StoreError("the input names no session_id and no --loop was given; nothing was written")
    return (PREFIX + slug)[:ID_CHARS]


def registered(repo: Path, loop_id: str, turn: Turn, title: str, goal: str) -> Manifest:
    """The loop's `loop.json`, written on the first turn; one that is there is left as it is.

    A folder this makes gets a `.gitignore` that ignores all of it: the session's id and the first
    line of each last message land in whatever repository the agent works in, and must not be
    published by its next `git add`. A folder that was there is somebody's, and stays as it is."""
    if loop_id in store.loop_ids(repo):
        return store.read_manifest(repo, loop_id)
    if (store.loop_dir(repo, loop_id) / MANIFEST_FILE).exists():
        raise StoreError(
            f"{loop_id}/{MANIFEST_FILE} is there and is not of this protocol; nothing was written"
        )
    manifest = Manifest(
        id=loop_id,
        title=title or (f"Agent session {turn.session}" if turn.session else ""),
        brief=Brief(goal=goal),
        steps=[Step(id=STEP, name="Agent turn")],
        pace=PACE,
    )
    made = not store.loop_dir(repo, loop_id).exists()
    store.write_manifest(repo, manifest)
    if made:
        with (store.loop_dir(repo, loop_id) / IGNORE_FILE).open("x", encoding="utf-8") as ignore:
            ignore.write("*\n")
    return manifest


def record(repo: Path, loop_id: str, event: AnyEvent) -> None:
    """Append one event, refused where `validate` would call it a problem, as `emit` refuses it."""
    report = before_writing(repo, loop_id, event)
    if report.problems:
        raise StoreError(f"not recorded: {'; '.join(report.problems)}")
    store.append_event(repo, loop_id, event)


def transcript_in(repo: Path, turn: Turn) -> str | None:
    """The transcript's path if the file lies inside the repository, where a loop may name it."""
    if not turn.transcript:
        return None
    named = Path(turn.transcript).expanduser()
    path = (named if named.is_absolute() else turn.cwd / named).resolve()
    if not path.is_relative_to(repo) or ".git" in path.relative_to(repo).parts or not path.is_file():
        return None
    return path.relative_to(repo).as_posix()


def said(entry: dict[str, Any]) -> str:
    """One inbox entry as a sentence for the agent. A kind this version does not know is passed on
    by its name with its text: a later release adds kinds, and a session must not lose one."""
    kind, text = str(entry.get("kind", "")), " ".join(str(entry.get("text", "")).split())
    finding = entry.get("finding")
    if kind != "reply":
        return f"The person sent `{kind}`: {text}" if text else f"The person sent `{kind}`."
    if isinstance(finding, dict):
        settled = f"finding {finding.get('id')} of step {finding.get('step')} as {finding.get('resolution')}"
        return f"The person settled {settled}: {text}" if text else f"The person settled {settled}."
    if entry.get("question"):
        return f"The person answered: {text or entry.get('choice', '')}"
    return f"The person says: {text}"


def left_out(entries: list[dict[str, Any]], good: list[dict[str, Any]]) -> tuple[str, ...]:
    """A line for standard error where entries were taken and not handed on, as `inbox` writes it."""
    missing = len(entries) - len(good)
    if not missing:
        return ()
    unchecked = any(entry["signed"] is None for entry in entries)
    why = (
        "this loop's key cannot be read, so nothing was checked"
        if unchecked
        else "not from the board, or stale"
    )
    return (f"{missing} inbox entr{'y' if missing == 1 else 'ies'} not handed on: {why}",)


def held_by_pause(good: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The entries a pause leaves unread, so the turn that goes on hands them to the agent: all but
    the `pause` and `resume` entries themselves. None where a stop came too, since a stop ends the
    session, and none where the last of the `pause` and `resume` entries is a resume."""
    words = [entry["kind"] for entry in good if entry["kind"] in PAUSE_WORDS]
    if words[-1:] != ["pause"] or any(entry["kind"] == "stop" for entry in good):
        return []
    return [entry for entry in good if entry["kind"] not in PAUSE_WORDS]


def answer_for(good: list[dict[str, Any]]) -> str:
    """The hook's answer to the agent: nothing where nothing waits, the end of the turn for a stop
    or a pause, else the entries as the agent's next instruction.

    A pause ends the turn as a stop does, since a block would make the agent carry on; of several
    `pause` and `resume` entries the last decides, and one without text is not handed on. What came
    with a stop is shown to the person, for good; what came with a pause is shown and waits."""
    notes = [
        said(entry)
        for entry in good
        if entry["kind"] != "stop" and (entry["kind"] not in PAUSE_WORDS or entry.get("text"))
    ]
    words = [entry["kind"] for entry in good if entry["kind"] in PAUSE_WORDS]
    if any(entry["kind"] == "stop" for entry in good):
        unread = f" Sent with it and not handed to the agent: {' '.join(notes)}" if notes else ""
        return json.dumps({"continue": False, "stopReason": STOPPED + unread}, ensure_ascii=False)
    if words[-1:] == ["pause"]:
        waiting = [said(entry) for entry in held_by_pause(good)]
        own = [said(entry) for entry in good if entry["kind"] in PAUSE_WORDS and entry.get("text")]
        later = f" {HANDED_LATER} {' '.join(waiting)}" if waiting else ""
        reason = " ".join([PAUSED, *own]) + later
        return json.dumps({"continue": False, "stopReason": reason}, ensure_ascii=False)
    if not notes:
        return ""
    return json.dumps({"decision": "block", "reason": "\n".join([STEERING, *notes])}, ensure_ascii=False)


def stop(text: str, loop: str = "", title: str = "", goal: str = "") -> Answer:
    """Report the turn that ended as the loop's next round and take what waits in its inbox.

    Only entries the board signed for this loop are handed on, each once: they are marked read here,
    so a hook that runs again while the agent acts on them finds nothing and lets the turn end.
    What came with a pause is not marked read: it waits for the turn that goes on.
    The answer is made before the entries are marked read, and it is returned once they are,
    whatever fails after: an entry that is shown as taken has reached the agent, or the person
    with a stop, and one that could not be marked read is not handed on and waits for the next
    turn."""
    turn = read_turn(text)
    repo = repository(started_in(turn.cwd))
    loop_id = loop or loop_id_for(turn.session)
    manifest = registered(repo, loop_id, turn, title, goal)
    events, _ = store.read_events(repo, loop_id)
    numbers = [event.round for event in events if isinstance(event, RoundStarted | RoundFinished)]
    number = max(numbers, default=0) + 1
    record(repo, loop_id, RoundStarted(ts=now(), round=number))
    fresh = store.unread_inbox(repo, loop_id)
    entries = store.checked(repo, loop_id, fresh)
    good = [entry for entry in entries if entry["signed"] is True and not entry["stale"]]
    answer = Answer(answer_for(good), left_out(entries, good))
    held = {entry["id"] for entry in held_by_pause(good)}
    read = [entry.id for entry in fresh if entry.id not in held]
    if read:
        record(repo, loop_id, InboxRead(ts=now(), ids=read))
    try:
        finish(repo, loop_id, manifest, turn, number, stopped=any(e["kind"] == "stop" for e in good))
    except (StoreError, OSError) as error:
        named = " ".join(str(error).split()) or type(error).__name__
        return Answer(answer.output, (*answer.notes, f"round {number} was not written in full: {named}"))
    return answer


def finish(repo: Path, loop_id: str, manifest: Manifest, turn: Turn, number: int, *, stopped: bool) -> None:
    """The turn's step, where the loop lists it, and the end of the round."""
    if not manifest.steps or manifest.step(STEP):
        step = StepFinished(
            ts=now(),
            round=number,
            step=STEP,
            session=turn.session or None,
            model=turn.model,
            artifact=transcript_in(repo, turn),
        )
        record(repo, loop_id, step)
    end = RoundFinished(
        ts=now(),
        round=number,
        verdict="stopped" if stopped else "continue",
        stop_reason="person" if stopped else None,
        summary=turn.summary,
    )
    record(repo, loop_id, end)
