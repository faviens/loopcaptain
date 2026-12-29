"""The far end: what a machine answers when the sync of another machine asks over `ssh`.

One request, one reply, both JSON. The machine hands out the loops of the repositories its own
config watches, as its own board would list them, and nothing else: no request names a folder.
Whatever a request holds is data, never part of a command line.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from typing import Any

from loopcaptain.board.discover import Repo, find_repo, find_repos, git_branch, load_config, loops_of, reason
from loopcaptain.board.steer import Runner
from loopcaptain.protocol import store
from loopcaptain.protocol.models import EVENTS_FILE, INBOX_FILE, MANIFEST_FILE, now
from loopcaptain.protocol.signing import board_keys, read_board_keys, untrusted_ids
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.far_end")

#: The version of the requests and replies. A sync that speaks another is told so in words.
VERSION = 1
#: The most lines one delivery takes: a person sends a handful between two turns.
MAX_ENTRIES = 1000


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
        return pull(request.get("have", {}))
    if asked == "deliver":
        return deliver(request.get("key"), request.get("loop"), request.get("entries"))
    if asked == "start":
        return start(request.get("key"), request.get("loop"), request.get("command"))
    if asked == "end":
        return end(request.get("key"), request.get("loop"))
    raise StoreError(f"this machine's loopcaptain does not know the request {asked!r}")


def pull(have: object) -> dict[str, Any]:
    """Every loop of every watched repository. `have` names, by repository key and loop id, the
    size and SHA-256 of the log the asking machine holds, so only what the log gained is sent."""
    if not isinstance(have, Mapping):
        raise StoreError("`have` is an object: repository key, loop id, then size and sha256")
    runner = Runner()
    repos = []
    for repo in find_repos(load_config()):
        held = have.get(repo.key)
        held = held if isinstance(held, Mapping) else {}
        loops = [loop_reply(home, loop_id, held.get(loop_id), runner) for home, loop_id in loops_of(repo)]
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


def loop_reply(repo: Repo, loop_id: str, held: object, runner: Runner) -> dict[str, Any]:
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
            "events": tail(text_of(repo, loop_id, EVENTS_FILE), held),
            "inbox": text_of(repo, loop_id, INBOX_FILE),
            "untrusted": (
                None if read_board_keys() is None else sorted(untrusted_ids(inbox, loop_id, folder))
            ),
            "process": process_of(runner, repo, loop_id),
        }
    except (StoreError, OSError) as error:
        log.debug("cannot hand out %s in %s: %s", loop_id, repo.path, reason(error))
        return {"id": loop_id, "error": reason(error)}


def text_of(repo: Repo, loop_id: str, name: str) -> str:
    """The complete lines of one of a loop's line files; "" where the file is not there yet."""
    try:
        text = store.read_bounded(store.loop_dir(repo.path, loop_id) / name, store.MAX_LOG_BYTES)
    except FileNotFoundError:
        return ""
    return text[: text.rfind("\n") + 1]


def tail(text: str, held: object) -> dict[str, Any]:
    """What follows the bytes the asking machine holds, where the log still starts with them;
    else the whole log, from 0."""
    data = text.encode("utf-8")
    size = held.get("size") if isinstance(held, Mapping) else None
    if (
        isinstance(held, Mapping)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and 0 < size <= len(data)
        and hashlib.sha256(data[:size]).hexdigest() == held.get("sha256")
    ):
        return {"from": size, "text": data[size:].decode("utf-8")}
    return {"from": 0, "text": text}


def process_of(runner: Runner, repo: Repo, loop_id: str) -> dict[str, Any] | None:
    """The process this machine's board or far end last started for the loop, and whether it runs."""
    process = runner.process(repo, loop_id)
    if process is None:
        return None
    return {
        "pid": process.pid,
        "command": process.command,
        "started": process.started.isoformat(),
        "alive": process.alive,
        "confirmed": process.confirmed,
    }
