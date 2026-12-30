"""The far end: what a machine answers when the sync of another machine asks over `ssh`.

One request, one reply, both JSON. The machine hands out the loops of the repositories its own
config watches, as its own board would list them, and nothing else: no request names a folder.
Whatever a request holds is data, never part of a command line.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from fastapi import HTTPException

from loopcaptain.board.command import named_files, read_command
from loopcaptain.board.discover import Repo, find_repo, find_repos, git_branch, load_config, loops_of, reason
from loopcaptain.board.files import TEXT_SUFFIXES, inside, named_paths, read_bounded
from loopcaptain.board.steer import Runner
from loopcaptain.protocol import store
from loopcaptain.protocol.models import EVENTS_FILE, FOLDER, INBOX_FILE, MANIFEST_FILE, now
from loopcaptain.protocol.signing import board_keys, read_board_keys, untrusted_ids
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.far_end")

#: The version of the requests and replies. A sync that speaks another is told so in words.
VERSION = 1
#: The most lines one delivery takes: a person sends a handful between two turns.
MAX_ENTRIES = 1000
#: The most log text one reply carries, over all loops; what is left over comes with the next turns.
LOG_BYTES_A_TURN = 16_000_000
#: The most named files' text one reply carries; what is left over comes with the next turn.
MAX_FILES_BYTES = 8_000_000
#: The three files that are a loop, in lower case.
LOOP_FILES = frozenset({MANIFEST_FILE, EVENTS_FILE, INBOX_FILE})


def answer(request: object) -> dict[str, Any]:
    """The reply to one request: `{"ok": true, ...}`, or `{"ok": false, "error": "..."}`."""
    try:
        return {"ok": True, "version": VERSION, **answered(request)}
    except StoreError as error:
        return {"ok": False, "version": VERSION, "error": str(error)}


def answered(request: object) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise StoreError("a request is one JSON object")
    if request.get("version") != VERSION:
        raise StoreError(
            f"this machine's loopcaptain speaks version {VERSION} of the requests, "
            f"not {request.get('version')!r}: install the same loopcaptain on both machines"
        )
    asked = request.get("do")
    if asked == "pull":
        return pull(request.get("have", {}), request.get("have_files", {}))
    if asked == "deliver":
        return deliver(request.get("key"), request.get("loop"), request.get("entries"))
    if asked == "start":
        return start(request.get("key"), request.get("loop"), request.get("command"))
    if asked == "end":
        return end(request.get("key"), request.get("loop"))
    raise StoreError(f"this machine's loopcaptain does not know the request {asked!r}")


def pull(have: object, have_files: object) -> dict[str, Any]:
    """Every loop of every watched repository. `have` names, by repository key and loop id, the
    size and SHA-256 of the log the asking machine holds, so only what the log gained is sent;
    `have_files` names, by repository key and path, the SHA-256 of each named file it holds."""
    if not isinstance(have, Mapping) or not isinstance(have_files, Mapping):
        raise StoreError("`have` and `have_files` are objects, by repository key")
    runner = Runner()
    budget = [LOG_BYTES_A_TURN]
    room = [MAX_FILES_BYTES]
    repos = []
    for repo in find_repos(load_config()):
        held = have.get(repo.key)
        held = held if isinstance(held, Mapping) else {}
        files = have_files.get(repo.key)
        files = files if isinstance(files, Mapping) else {}
        loops = [
            loop_reply(home, loop_id, held.get(loop_id), files, runner, budget, room)
            for home, loop_id in loops_of(repo)
        ]
        repos.append({"key": repo.key, "loops": loops})
    return {"now": now().isoformat(), "repos": repos}


def watched_loop(key: object, loop_id: object) -> Repo:
    """The repository of a loop this machine handed out under that key and id. Only a loop of a
    watched repository is reached, as on this machine's own board; no request names a folder."""
    found = (
        find_repo(load_config(), key, loop_id) if isinstance(key, str) and isinstance(loop_id, str) else None
    )
    if found is None:
        raise StoreError(f"this machine watches no loop {str(loop_id)[:80]!r} in {str(key)[:80]!r}")
    return found


def deliver(key: object, loop_id: object, entries: object) -> dict[str, Any]:
    """Put what the person sent from another machine's board into the loop's inbox, each line
    once, signed with this machine's key. `held` names the lines the inbox holds after it."""
    if not isinstance(entries, list):
        raise StoreError("`entries` is the list of inbox lines to deliver")
    repo = watched_loop(key, loop_id)
    keys = board_keys()
    held: list[str] = []
    refused: list[dict[str, str]] = []
    for given in entries[:MAX_ENTRIES]:
        ident = str(given.get("id") or "") if isinstance(given, dict) else ""
        try:
            store.append_entry(repo.path, str(loop_id), given, keys)
            held.append(ident)
        except StoreError as error:
            refused.append({"id": ident, "error": str(error)})
    return {"held": held, "refused": refused}


def start(key: object, loop_id: object, command: object) -> dict[str, Any]:
    """Start a watched loop here, through this machine's own runner: without a shell, with the
    small environment, once. Only the command this machine's `loop.json` declares now is run, and
    only if it is the text the person read on the other machine's board."""
    repo = watched_loop(key, loop_id)
    manifest = store.read_manifest(repo.path, str(loop_id))
    if not isinstance(command, str) or command != manifest.commands.get("start", ""):
        raise StoreError("the start command changed on the machine; read it again and press Start")
    process = Runner().start(repo, manifest)
    return {"pid": process.pid, "said": f"started: {process.command} (pid {process.pid})"}


def end(key: object, loop_id: object) -> dict[str, Any]:
    """End the process this machine started for a watched loop."""
    repo = watched_loop(key, loop_id)
    ended = Runner().kill(repo, str(loop_id))
    return {"said": "the process was told to end" if ended else "the process had already ended"}


def loop_reply(
    repo: Repo,
    loop_id: str,
    held: object,
    held_files: Mapping[Any, Any],
    runner: Runner,
    budget: list[int],
    room: list[int],
) -> dict[str, Any]:
    """One loop's files and what only its machine knows; a loop that cannot be read is named with
    the reason, and the others are still sent."""
    try:
        folder = store.loop_dir(repo.path, loop_id)
        inbox, _ = store.read_inbox(repo.path, loop_id)
        return {
            "id": loop_id,
            "path": str(repo.path),
            "branch": git_branch(repo.path),
            "manifest": store.read_bounded(folder / MANIFEST_FILE, store.MAX_MANIFEST_BYTES),
            "events": tail(text_of(repo, loop_id, EVENTS_FILE), held, budget),
            "inbox": text_of(repo, loop_id, INBOX_FILE),
            "untrusted": (
                None if read_board_keys() is None else sorted(untrusted_ids(inbox, loop_id, folder))
            ),
            "process": process_of(runner, repo, loop_id),
            "files": named_files_of(repo, loop_id, held_files, room),
        }
    except (StoreError, OSError) as error:
        log.debug("cannot hand out %s in %s: %s", loop_id, repo.path, reason(error))
        return {"id": loop_id, "error": reason(error)}


def named_files_of(repo: Repo, loop_id: str, held: Mapping[Any, Any], room: list[int]) -> dict[str, Any]:
    """The files this loop names that this machine's board would show: text files inside the
    repository, none with a private name, each within the size the board shows. `names` lists
    them all; `texts` holds those the asking machine does not hold in this state, as far as
    `room` has bytes left: all loops of one reply share `MAX_FILES_BYTES`, the rest comes at the
    next turns."""
    manifest = store.read_manifest(repo.path, loop_id)
    events, _ = store.read_events(repo.path, loop_id)
    records = [manifest.model_dump(mode="json"), *(event.model_dump(mode="json") for event in events)]
    command = read_command(manifest.commands.get("start", ""))
    root = repo.path.resolve()
    names: list[str] = []
    texts: dict[str, str] = {}
    for named in sorted(named_paths(records) | frozenset(named_files(repo.path, command.argv))):
        if PurePosixPath(named).suffix.lower() not in TEXT_SUFFIXES:
            continue  # before the disk is asked: every text of every record is a candidate
        try:
            target = inside(repo.path, named)
            relative = target.relative_to(root)
            parts = relative.parts
            if parts[0].lower() == FOLDER and not (
                len(parts) > 2 and parts[:2] == (FOLDER, loop_id) and parts[2].lower() not in LOOP_FILES
            ):
                continue  # the three files travel as the loop, and no other loop's folder is read
            _, data = read_bounded(repo.path, target)
            text = data.decode("utf-8") if data is not None else None
        except (HTTPException, OSError, ValueError):
            continue
        if data is None or text is None:
            continue
        names.append(relative.as_posix())
        if held.get(relative.as_posix()) != hashlib.sha256(data).hexdigest() and len(data) <= room[0]:
            texts[relative.as_posix()] = text
            room[0] -= len(data)
    return {"names": names, "texts": texts}


def text_of(repo: Repo, loop_id: str, name: str) -> str:
    """The complete lines of one of a loop's line files; "" where the file is not there yet."""
    try:
        text = store.read_bounded(store.loop_dir(repo.path, loop_id) / name, store.MAX_LOG_BYTES)
    except FileNotFoundError:
        return ""
    return text[: text.rfind("\n") + 1]


def tail(text: str, held: object, budget: list[int]) -> dict[str, Any]:
    """What follows the bytes the asking machine holds, where the log still starts with them;
    else the log from 0. No more than `budget` has left for this reply, cut at the end of a line:
    the rest comes with the next turns, so the first reply of a machine with long logs stays one
    the asking machine reads. `more` says that lines were held back, so a reply with no text is
    not read as an empty log."""
    data = text.encode("utf-8")
    size = held.get("size") if isinstance(held, Mapping) else None
    known = (
        isinstance(held, Mapping)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and 0 < size <= len(data)
        and hashlib.sha256(data[:size]).hexdigest() == held.get("sha256")
    )
    start = size if known and isinstance(size, int) else 0
    rest = whole = data[start:]
    if len(rest) > budget[0]:
        cut = rest.rfind(b"\n", 0, budget[0]) + 1
        if cut == 0 and budget[0] == LOG_BYTES_A_TURN:
            cut = rest.find(b"\n") + 1  # one line longer than a whole reply's share still travels
        rest = rest[:cut]
    budget[0] -= len(rest)
    return {"from": start, "text": rest.decode("utf-8"), "more": len(rest) < len(whole)}


def process_of(runner: Runner, repo: Repo, loop_id: str) -> dict[str, Any] | None:
    """The process this machine's board or far end last started for the loop, whether it runs, and
    the last lines it printed, as this machine's own board shows them."""
    process = runner.process(repo, loop_id)
    if process is None:
        return None
    return {
        "pid": process.pid,
        "command": process.command,
        "started": process.started.isoformat(),
        "alive": process.alive,
        "confirmed": process.confirmed,
        "printed": runner.log_tail(repo, loop_id),
    }
