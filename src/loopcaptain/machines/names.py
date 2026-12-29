"""Which other machines the person named, and where the copy of each machine's loops lies.

A machine is named as `ssh` reaches it: a host of `~/.ssh/config`, or `user@host`. The names are
read from the person's own config alone, as the `notify` address is: a config that comes with a
checkout must not be able to make the sync contact a host.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml

from loopcaptain.board.discover import (
    config_target,
    edited_text,
    own_config,
    read_lists,
    safe_key,
    unparsed,
    write_config,
)
from loopcaptain.board.places import machines_home
from loopcaptain.protocol.store import StoreError

log = logging.getLogger("loopcaptain.machines")

KEY = "machines"
#: A host name, with a user before it or without. The first character is a letter or a digit, so
#: no name reads as an option of `ssh`; nothing in it means anything to a shell.
PLAIN = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_NAME_CHARS = 255
REPOS_FOLDER = "repos"


def is_plain(name: object) -> bool:
    return isinstance(name, str) and len(name) <= MAX_NAME_CHARS and PLAIN.fullmatch(name) is not None


def named_machines() -> tuple[str, ...]:
    """The machines of the person's own config, each once, in the order written. An entry that is
    no plain name is passed over: one bad line must not blank the board."""
    path = own_config()
    if path is None:
        return ()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        log.debug("%s: %s", path.name, unparsed(error))
        return ()
    listed = data.get(KEY) if isinstance(data, dict) else None
    if not isinstance(listed, list):
        return ()
    plain = [name for name in listed if is_plain(name)]
    if len(plain) < len(listed):
        log.warning(
            "%s: %d entry(ies) under `%s` are no plain host name", path.name, len(listed) - len(plain), KEY
        )
    return tuple(dict.fromkeys(plain))


def folder_of(name: str) -> Path:
    """Where the copy of one machine's loops and its last answer are kept."""
    return machines_home() / safe_key(name)


def repos_of(name: str) -> Path:
    """The folder whose sub-folders are the copies of a machine's repositories."""
    return folder_of(name) / REPOS_FOLDER


def edit_machines(*, add: str | None = None, remove: str | None = None) -> list[str]:
    """Add a machine to the person's own config or take one out; returns what changed, in words.
    The file keeps its comments and its other lines."""
    target = config_target()
    text, loaded = read_lists(target)
    listed = loaded.get(KEY) or []
    if not isinstance(listed, list):
        raise StoreError(f"{target}: `{KEY}` must be a list of names; nothing was written")
    names = list(listed)
    if add is not None:
        if not is_plain(add):
            raise StoreError(
                f"{add!r} is not a name `ssh` reaches a machine under: a host of ~/.ssh/config, "
                "or user@host, of letters, digits, '.', '-' and '_'"
            )
        if add in names:
            return [f"{add} is already under {KEY}"]
        names.append(add)
        edited, change = edited_text(text, KEY, add=add), f"added {add} to {KEY}"
    elif remove is not None:
        if remove not in names:
            return [f"{remove} is not in {target}"]
        edited = edited_text(text, KEY, drop=names.index(remove))
        names.remove(remove)
        change = f"removed {remove} from {KEY}"
    else:
        return []
    kept = edited is not None and listed_in(edited) == names
    write_config(
        target, edited if kept and edited else yaml.safe_dump({**loaded, KEY: names}, sort_keys=False)
    )
    return [f"{target}: {change}"]


def listed_in(text: str) -> object:
    """What a config text lists as machines; None where it no longer reads as a config."""
    try:
        loaded = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    return list(loaded.get(KEY) or []) if isinstance(loaded, dict) else None
