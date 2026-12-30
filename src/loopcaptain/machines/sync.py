"""One turn of the sync: ask a machine where its loops stand and keep a copy the board can read.

The copy is a folder like any watched repository, `<state>/machines/<name>/repos/<key>/.loops/`,
so every page reads it as it reads a local loop. Beside it, `machine.json` holds what a folder
cannot say: when the machine last answered, and per loop what only its machine knows.

Everything a machine sends is untrusted: a name from it is checked before it becomes a path, and
an entry that fails is left out and named.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from loopcaptain.board.copies import (
    HEARD_FILE,
    REQUEST_KEPT,
    Heard,
    folder_of,
    heard_of,
    repos_of,
    requests_of,
)
from loopcaptain.board.discover import named_machines, safe_key
from loopcaptain.board.files import TEXT_SUFFIXES, is_private
from loopcaptain.board.steer import private_folder, write_private
from loopcaptain.machines.far_end import LOOP_FILES, VERSION
from loopcaptain.protocol.models import EVENTS_FILE, FOLDER, INBOX_FILE, MANIFEST_FILE, is_slug, now
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.sync")

#: How one machine is asked: its name and a request in, its reply out; `StoreError` where it did
#: not answer.
Ask = Callable[[str, dict[str, Any]], dict[str, Any]]

#: `ssh` never asks for a password or a passphrase, and gives up on a host that does not answer.
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
#: What runs on the machine, the same for every machine and every request. `ssh` gives a command
#: a short `PATH`, without the folders a terminal there searches: the login shell is asked for
#: its own first (the last line it prints, after whatever a profile says), so that a loop started
#: from here finds the tools it finds when started there. `uv tool install` puts the command
#: itself into `~/.local/bin`.
FAR_COMMAND = (
    """exec sh -c 'p=$("${SHELL:-sh}" -lc "echo; printenv PATH" </dev/null 2>/dev/null | tail -n 1); """
    """PATH="$HOME/.local/bin:${p:-$PATH}" exec loopcaptain far-end'"""
)
TIMEOUT_S = 60.0
MAX_REPLY_BYTES = 64_000_000
#: `ssh` itself failed: no route, no key, a host that refused.
SSH_FAILED = 255
NOT_FOUND = 127
SAID_CHARS = 300
PRIVATE_MODE = 0o600
#: How long a copy whose loop the machine no longer lists is kept for a line not delivered yet.
KEPT_UNDELIVERED = timedelta(days=1)
#: A repository key is a folder name here; no file system takes much more.
MAX_KEY_CHARS = 100


def keep(name: str, heard: Heard) -> Heard:
    """Write down what a turn heard. Nothing is written for a machine that is named no more: a
    turn under way while it was removed would bring its folder back."""
    if name not in named_machines():
        return heard
    kept = {
        "heard": heard.heard.isoformat() if heard.heard else None,
        "error": heard.error,
        "left_out": list(heard.left_out),
        "loops": heard.loops_known,
    }
    write_private(folder_of(name) / HEARD_FILE, json.dumps(kept, ensure_ascii=False) + "\n")
    return heard


def turn(name: str, ask: Ask) -> Heard:
    """Ask one machine once and bring its copy up to date. A machine that does not answer, or
    refuses, keeps its copy and its last answer, with the reason beside them."""
    before = heard_of(name)
    if name not in named_machines():
        return before  # taken off meanwhile: nothing is asked, nothing is written
    said = carry(name, ask)
    try:
        request = {"version": VERSION, "do": "pull", "have": have_of(name), "have_files": files_held(name)}
        reply = cleaned(ask(name, request))
        if reply.get("ok") is not True:
            raise StoreError(str(reply.get("error") or "the machine refused without a reason")[:SAID_CHARS])
        repos = reply.get("repos")
        if not isinstance(repos, list):
            raise StoreError("the machine's reply cannot be read: it lists no repositories")
    except StoreError as error:
        told = {
            where: {**known, **({"last": said[where]} if where in said else {})}
            for where, known in before.loops_known.items()
        }
        return keep(name, Heard(before.heard, str(error), before.left_out, told))
    known: dict[str, Mapping[str, Any]] = {}
    left_out: list[str] = []
    rejected: set[str] = set()
    failed = ""
    listed = {
        repo.get("key") for repo in repos if isinstance(repo, dict) and isinstance(repo.get("key"), str)
    }
    seen: set[str] = set()
    moved: set[str] = set()
    for repo in repos:
        key = repo.get("key") if isinstance(repo, dict) else None
        loops = repo.get("loops") if isinstance(repo, dict) else None
        if not isinstance(key, str) or not is_key(key) or not isinstance(loops, list):
            left_out.append(f"a repository named {str(key)[:SAID_CHARS]!r}")
            continue
        if key.lower() in seen:
            # One folder on a disk that ignores case: the second would overwrite the first.
            left_out.append(f"a repository named {key!r}, as another but for upper and lower case")
            continue
        seen.add(key.lower())
        named: set[str] = set()
        for loop in loops:
            loop_id = loop.get("id") if isinstance(loop, dict) else None
            if not isinstance(loop_id, str) or not is_slug(loop_id):
                left_out.append(f"{key}: a loop named {str(loop_id)[:SAID_CHARS]!r}")
                continue
            problem = str(loop.get("error") or "")[:SAID_CHARS]
            try:
                problem = problem or copied(repos_of(name) / key / FOLDER / loop_id, loop)
                if not problem:
                    named |= files_copied(repos_of(name) / key, loop_id, loop.get("files"))
                    moved |= moved_in(name, before, listed, key, loop_id, str(loop.get("path") or ""))
            except (OSError, ValueError) as error:
                # A name too long, a file where a folder is: this loop is left out, the rest is kept.
                problem = f"cannot be copied: {error.strerror if isinstance(error, OSError) else error}"
            if problem:
                left_out.append(f"{key}/{loop_id}: {problem}")
            if problem and not loop.get("error"):
                rejected.add(f"{key}/{loop_id}")
                continue
            holds, undelivered = delivered(name, ask, key, loop_id, loop) if not problem else ([], "")
            failed = failed or undelivered
            known[f"{key}/{loop_id}"] = {
                "held": holds,
                "last": said.get(f"{key}/{loop_id}") or before.loop(key, loop_id).get("last"),
                "path": str(loop.get("path") or ""),
                "branch": str(loop.get("branch") or "")[:SAID_CHARS],
                "untrusted": loop.get("untrusted") if isinstance(loop.get("untrusted"), list) else None,
                "process": loop.get("process") if isinstance(loop.get("process"), dict) else None,
                "error": problem,
            }
        files_pruned(repos_of(name) / key, named)
    prune(repos_of(name), {*known, *rejected, *(waiting_lines(name, before) - moved)})
    return keep(name, Heard(now(), failed, tuple(left_out), known))


def carry(name: str, ask: Ask) -> dict[str, dict[str, Any]]:
    """Send the machine every Start and End the person asked for on this board, oldest first, and
    return what it said to each, by `<repository key>/<loop id>`.

    Each request is sent once, whatever becomes of it. One that waited longer than `REQUEST_KEPT`
    for a sync to run is not sent at all: a Start that ran hours after it was pressed would start
    something nobody is looking at."""
    results: dict[str, dict[str, Any]] = {}
    for path in sorted(requests_of(name).glob("*.json")):
        try:
            wanted = json.loads(path.read_text(encoding="utf-8"))
            do, key, loop_id = wanted["do"], wanted["key"], wanted["loop"]
            asked = datetime.fromisoformat(wanted["asked"])
            if do not in ("start", "end") or not isinstance(key, str) or not isinstance(loop_id, str):
                raise ValueError("not a request")
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.warning("dropped an unreadable request for %s: %s", name, error)
            path.unlink(missing_ok=True)
            continue
        where, at = f"{key}/{loop_id}", now()
        if at - asked > REQUEST_KEPT:
            path.unlink(missing_ok=True)
            late = f"{name} did not answer for two minutes; nothing was sent"
            results[where] = {"do": do, "ok": False, "text": late, "at": at.isoformat()}
            continue
        request = {"version": VERSION, "do": do, "key": key, "loop": loop_id}
        # Gone before it is sent, so it is sent once: the machine may start the command and its
        # answer be lost on the way, and a request sent again would start it again.
        path.unlink(missing_ok=True)
        try:
            reply = cleaned(ask(name, {**request, "command": wanted.get("command", "")}))
            ok, text = reply.get("ok") is True, str(reply.get("said") or reply.get("error") or "")
        except StoreError as error:
            again = "Start" if do == "start" else "End"
            ok, text = False, f"no answer from {name} ({error}); look at the loop, then press {again} again"
        results[where] = {"do": do, "ok": ok, "text": text[:SAID_CHARS], "at": at.isoformat()}
    return results


def moved_in(name: str, before: Heard, listed: set[Any], key: str, loop_id: str, path: str) -> set[str]:
    """Bring along what waits in an earlier copy of this loop: the same folder on the machine,
    which it handed out under another key before (a second watched folder of the same name gives
    both a longer key). Its inbox lines join this copy's, so an answer not delivered yet is
    delivered under the new key. Returns the earlier copies, as `<repository key>/<loop id>`."""
    found: set[str] = set()
    for where, was in before.loops_known.items():
        old_key, _, old_loop = where.rpartition("/")
        if not path or old_loop != loop_id or old_key == key or old_key in listed or was.get("path") != path:
            continue
        try:
            waiting = (repos_of(name) / old_key / FOLDER / loop_id / INBOX_FILE).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            waiting = ""
        merge_lines(repos_of(name) / key / FOLDER / loop_id / INBOX_FILE, waiting)
        found.add(where)
    return found


def lines_of(text: str) -> dict[str, dict[str, Any]]:
    """The inbox lines of a text that are objects with an id, by that id."""
    found: dict[str, dict[str, Any]] = {}
    for line in text.split("\n"):
        try:
            entry = json.loads(line) if line.strip() else None
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found[entry["id"]] = entry
    return found


def delivered(name: str, ask: Ask, key: str, loop_id: str, loop: Mapping[str, Any]) -> tuple[list[str], str]:
    """Send the machine every line of the copy's inbox that its own inbox lacks: what the person
    sent from this board since the last turn. Returns the ids the machine holds after it, and why
    a line could not be delivered, "" where all were; such a line is tried again next turn."""
    there = lines_of(str(loop.get("inbox") or ""))
    try:
        ours = lines_of((repos_of(name) / key / FOLDER / loop_id / INBOX_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        ours = {}
    waiting = [entry for ident, entry in ours.items() if ident not in there]
    if not waiting:
        return sorted(there), ""
    request = {"version": VERSION, "do": "deliver", "key": key, "loop": loop_id, "entries": waiting}
    try:
        reply = cleaned(ask(name, request))
    except StoreError as error:
        return sorted(there), f"{key}/{loop_id}: {len(waiting)} line(s) not delivered: {error}"
    taken = reply.get("held") if reply.get("ok") is True else None
    held = {
        *there,
        *(ident for ident in (taken if isinstance(taken, list) else []) if isinstance(ident, str)),
    }
    missing = [entry["id"] for entry in waiting if entry["id"] not in held]
    why = str(reply.get("error") or reply.get("refused") or "the machine did not take them")[:SAID_CHARS]
    return sorted(held), f"{key}/{loop_id}: {len(missing)} line(s) not delivered: {why}" if missing else ""


def cleaned(value: Any) -> Any:
    """A machine's reply with every text made one that can be written and shown: a character that
    is half of a pair, which JSON can carry and no file can hold, becomes a question mark."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, dict):
        return {cleaned(key): cleaned(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [cleaned(inner) for inner in value]
    return value


def waiting_lines(name: str, before: Heard) -> set[str]:
    """The copied loops, as `<repository key>/<loop id>`, whose inbox holds a line written in the
    last day that the machine did not hold when it last answered: an answer or a stop that still
    has to be delivered. Such a copy stays although the machine did not list the loop this turn,
    which a folder that was unreadable for a moment also causes."""
    found: set[str] = set()
    for inbox in repos_of(name).glob(f"*/{FOLDER}/*/{INBOX_FILE}"):
        key, loop_id = inbox.parent.parent.parent.name, inbox.parent.name
        try:
            fresh = now().timestamp() - inbox.stat().st_mtime < KEPT_UNDELIVERED.total_seconds()
            ours = lines_of(inbox.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        held = before.loop(key, loop_id).get("held")
        if fresh and set(ours) - set(held if isinstance(held, list) else []):
            found.add(f"{key}/{loop_id}")
    return found


def is_key(key: str) -> bool:
    """Whether a repository key from a machine can name a folder of its own inside the copy."""
    return key == safe_key(key) and key.strip(".") != "" and len(key) <= MAX_KEY_CHARS


def have_of(name: str) -> dict[str, dict[str, dict[str, Any]]]:
    """The size and SHA-256 of each copied log, by repository key and loop id: what `pull` skips."""
    have: dict[str, dict[str, dict[str, Any]]] = {}
    for log_file in sorted(repos_of(name).glob(f"*/{FOLDER}/*/{EVENTS_FILE}")):
        try:
            data = log_file.read_bytes()
        except OSError:
            continue
        loop, key = log_file.parent.name, log_file.parent.parent.parent.name
        have.setdefault(key, {})[loop] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return have


def named_file(root: Path, loop_id: str, name: object) -> Path | None:
    """The place in a copied repository for a file a machine says a loop names, or None where the
    name is not one this board would show or would not stay inside the copy: an absolute path, a
    step upwards, a private name, a file that is no text. Of the loops' folders only this loop's
    own is written to, and never one of the three files that are the loop."""
    if not isinstance(name, str) or not name:
        return None
    path = PurePosixPath(name)
    parts = path.parts
    if path.is_absolute() or ".." in parts or not parts or "\0" in name:
        return None
    if parts[0].lower() == FOLDER and not (
        len(parts) > 2 and parts[:2] == (FOLDER, loop_id) and parts[2].lower() not in LOOP_FILES
    ):
        return None
    if any(is_private(part) for part in parts) or path.suffix.lower() not in TEXT_SUFFIXES:
        return None
    target = root.joinpath(*parts)
    try:
        inside = target.parent.resolve().is_relative_to(root.resolve())
    except OSError:
        return None
    return target if inside and not target.is_symlink() else None


def files_copied(root: Path, loop_id: str, files: object) -> set[str]:
    """Write the named files a machine sent into the copied repository; returns the names of all
    the files the loop names there, sent this turn or held from an earlier one."""
    names = files.get("names") if isinstance(files, dict) else None
    texts = files.get("texts") if isinstance(files, dict) else None
    kept = {name for name in (names if isinstance(names, list) else []) if named_file(root, loop_id, name)}
    for name, text in (texts if isinstance(texts, dict) else {}).items():
        target = named_file(root, loop_id, name)
        if target is None or name not in kept or not isinstance(text, str):
            continue
        if not same_text(target, text):
            private_folder(target.parent)
            write_private(target, text)
    return kept


def copied_files(root: Path) -> list[Path]:
    """The named files a copied repository holds: every file but the three of each loop."""
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink() and not is_loop_file(path.relative_to(root).parts)
    )


def is_loop_file(parts: tuple[str, ...]) -> bool:
    """Whether a path inside a copied repository is one of the files that are a loop, or lies in
    the loops' folder outside any loop: what travels as the loop, never as a named file."""
    return parts[0].lower() == FOLDER and (len(parts) < 3 or parts[2].lower() in LOOP_FILES)


def files_held(name: str) -> dict[str, dict[str, str]]:
    """The SHA-256 of each copied named file, by repository key and path: what `pull` skips."""
    held: dict[str, dict[str, str]] = {}
    for repo in sorted(repos_of(name).glob("*")):
        for path in copied_files(repo):
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            held.setdefault(repo.name, {})[path.relative_to(repo).as_posix()] = digest
    return held


def files_pruned(root: Path, named: set[str]) -> None:
    """Take out of a copied repository every file no loop names there any more, and the folders
    that emptied."""
    for path in copied_files(root):
        if path.relative_to(root).as_posix() not in named:
            path.unlink(missing_ok=True)
    for folder in sorted((path for path in root.rglob("*") if path.is_dir()), reverse=True):
        if folder.relative_to(root).parts[0].lower() != FOLDER and not any(folder.iterdir()):
            folder.rmdir()


def copied(folder: Path, loop: Mapping[str, Any]) -> str:
    """Write one loop's files into its copy; "" when done, else why nothing of it was written."""
    manifest, events, inbox = loop.get("manifest"), loop.get("events"), loop.get("inbox")
    start = events.get("from") if isinstance(events, dict) else None
    gained = events.get("text") if isinstance(events, dict) else None
    if not (isinstance(manifest, str) and isinstance(inbox, str) and isinstance(gained, str)):
        return "its files are not text"
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        return "its log names no place to go on from"
    log_file = folder / EVENTS_FILE
    try:
        size = log_file.stat().st_size
    except OSError:
        size = 0
    if start not in (0, size):
        return "its log goes on from a place the copy does not have"
    private_folder(folder)
    if not same_text(folder / MANIFEST_FILE, manifest):
        write_private(folder / MANIFEST_FILE, manifest)
    if start == 0:
        held_back = not gained and isinstance(events, dict) and events.get("more") is True
        if not held_back and not same_text(log_file, gained):
            write_private(log_file, gained)
    elif gained:
        append_text(log_file, gained)
    merge_lines(folder / INBOX_FILE, inbox)
    return ""


def same_text(path: Path, text: str) -> bool:
    """Whether a file already holds this text: a file that did not change is not written, so the
    page that watches its time does not reload."""
    try:
        return path.read_bytes() == text.encode("utf-8")
    except OSError:
        return False


def append_text(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, PRIVATE_MODE)
    try:
        os.write(descriptor, text.encode("utf-8"))
    finally:
        os.close(descriptor)


def line_id(line: str) -> str:
    """What makes two inbox lines the same line: their `id`; the whole line where it has none."""
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return line
    found = entry.get("id") if isinstance(entry, dict) else None
    return found if isinstance(found, str) and found else line


def merge_lines(path: Path, theirs: str) -> None:
    """Append to the copy's inbox every line of the machine's inbox it lacks. An inbox only grows,
    so nothing is ever taken out, and the board may append to the same file at any moment."""
    try:
        ours = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        ours = ""
    have = {line_id(line) for line in ours.split("\n") if line.strip()}
    fresh = [line for line in theirs.split("\n") if line.strip() and line_id(line) not in have]
    if fresh:
        append_text(path, "".join(f"{line}\n" for line in fresh))


def prune(root: Path, known: set[str]) -> None:
    """Take out of the copy every loop and repository the machine no longer lists."""
    for folder in sorted(root.glob(f"*/{FOLDER}/*")):
        if f"{folder.parent.parent.name}/{folder.name}" not in known:
            shutil.rmtree(folder, ignore_errors=True)
    for repo in sorted(root.glob("*")):
        if not any((repo / FOLDER).glob("*")):
            shutil.rmtree(repo, ignore_errors=True)


def ssh_argv(name: str) -> list[str]:
    """The command line for one machine. Of the machine it holds the name, which is a plain host
    name (`names.is_plain`); of a loop or a request it holds nothing."""
    return ["ssh", *SSH_OPTIONS, "--", name, FAR_COMMAND]


def over_ssh(name: str, request: dict[str, Any]) -> dict[str, Any]:
    return run_far(ssh_argv(name), request)


def run_far(
    argv: list[str],
    request: dict[str, Any],
    *,
    timeout: float = TIMEOUT_S,
    limit: int = MAX_REPLY_BYTES,
) -> dict[str, Any]:
    """Run the program that reaches a machine's far end: the request is its input, the reply its
    output. The output goes to a file, so a reply that never ends fills no memory."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            done = subprocess.run(
                argv, input=json.dumps(request).encode("utf-8"), stdout=out, stderr=err, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            raise StoreError(f"did not answer within {timeout:g} seconds") from None
        except OSError as error:
            raise StoreError(f"cannot run {argv[0]}: {error.strerror or error}") from error
        err.seek(0)
        said = " ".join(err.read(SAID_CHARS).decode("utf-8", errors="replace").split())
        if done.returncode == NOT_FOUND:
            raise StoreError("loopcaptain is not installed there (`uv tool install loopcaptain`)")
        if done.returncode == SSH_FAILED:
            raise StoreError(said or "ssh could not reach it")
        if out.tell() > limit:
            raise StoreError(f"sent more than {limit // 1_000_000} MB; nothing of it was read")
        out.seek(0)
        try:
            reply = json.loads(out.read().decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            reply = None
    if not isinstance(reply, dict):
        raise StoreError(f"no reply that can be read{f' ({said})' if said else ''}")
    return reply
