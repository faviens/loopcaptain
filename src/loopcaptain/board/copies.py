"""The copies of other machines' loops, as the board reads them: where each machine's copy lies
and what the sync last kept of the machine.

A machine is named as `ssh` reaches it: a host of `~/.ssh/config`, or `user@host`. Its copy is a
folder of repositories like any watched folder, `<state>/machines/<name>/repos/<key>/.loops/`;
beside it, `machine.json` holds what a folder cannot say. The sync writes both
(`machines/sync.py`); everything here only reads.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loopcaptain.board.places import machines_home
from loopcaptain.protocol.models import now
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.copies")

#: A host name, with a user before it or without. The first character is a letter or a digit, so
#: no name reads as an option of `ssh`; nothing in it means anything to a shell or leaves a folder.
PLAIN = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_NAME_CHARS = 255
REPOS_FOLDER = "repos"
HEARD_FILE = "machine.json"
REQUESTS_FOLDER = "requests"
#: A machine that did not answer for this long is named on the first page. The sync asks every
#: few seconds, so a minute of silence is a machine that is off, or a sync that does not run.
QUIET_AFTER = timedelta(seconds=60)
#: How long a Start or an End waits for a machine that is away before it is dropped.
REQUEST_KEPT = timedelta(seconds=120)


def is_plain(name: object) -> bool:
    return isinstance(name, str) and len(name) <= MAX_NAME_CHARS and PLAIN.fullmatch(name) is not None


def folder_of(name: str) -> Path:
    """Where the copy of one machine's loops and its last answer are kept."""
    if not is_plain(name):
        raise StoreError(f"{name!r} is not a name a machine is reached under")
    return machines_home() / name


def repos_of(name: str) -> Path:
    """The folder whose sub-folders are the copies of a machine's repositories."""
    return folder_of(name) / REPOS_FOLDER


@dataclass(frozen=True)
class Heard:
    """What is known of a machine: when it last answered, why it did not, and per loop
    (`<repository key>/<loop id>`) what only the machine knows."""

    heard: datetime | None = None
    error: str = ""
    left_out: tuple[str, ...] = ()
    loops_known: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def loops(self) -> int:
        return len(self.loops_known)

    def loop(self, key: str, loop_id: str) -> Mapping[str, Any]:
        return self.loops_known.get(f"{key}/{loop_id}", {})

    def quiet(self, at: datetime | None = None) -> bool:
        """Whether the machine was not heard from lately: its loops are shown as they last stood."""
        return self.heard is None or (at or now()) - self.heard > QUIET_AFTER


def heard_of(name: str) -> Heard:
    """What the last turns of the sync kept of a machine; an empty answer where there is none to read."""
    try:
        kept = json.loads((folder_of(name) / HEARD_FILE).read_text(encoding="utf-8"))
        heard = kept.get("heard")
        loops = kept.get("loops")
        return Heard(
            heard=datetime.fromisoformat(heard) if isinstance(heard, str) else None,
            error=str(kept.get("error") or ""),
            left_out=tuple(str(item) for item in kept.get("left_out") or ()),
            loops_known={
                str(key): value
                for key, value in (loops if isinstance(loops, dict) else {}).items()
                if isinstance(value, dict)
            },
        )
    except FileNotFoundError:
        return Heard()
    except (OSError, ValueError, AttributeError, TypeError) as error:
        log.warning("unreadable %s of %s: %s", HEARD_FILE, name, error)
        return Heard()


def requests_of(name: str) -> Path:
    """Where a Start or an End for a loop of this machine waits for the sync's next turn."""
    return folder_of(name) / REQUESTS_FOLDER


def waiting_there(machine: str, key: str, loop_id: str) -> str:
    """What the person asked for a loop on another machine that the sync has not carried yet:
    "start", "end", or "" where nothing waits. One that waited longer than `REQUEST_KEPT` is
    sent no more, so it does not read as on its way where no sync runs."""
    for path in sorted(requests_of(machine).glob("*.json")):
        try:
            wanted = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(wanted, dict) or (wanted.get("key"), wanted.get("loop")) != (key, loop_id):
            continue
        try:
            late = now() - datetime.fromisoformat(str(wanted.get("asked"))) > REQUEST_KEPT
        except (ValueError, TypeError):
            late = True
        if not late:
            return str(wanted.get("do") or "")
    return ""
