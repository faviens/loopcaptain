"""Naming a machine and taking one off: the `machines` list of the person's own config.

The board reads the list in `board/discover.py` (`named_machines`); this writes it.
"""

from __future__ import annotations

import yaml

from loopcaptain.board.copies import is_plain
from loopcaptain.board.discover import MACHINES_KEY as KEY
from loopcaptain.board.discover import config_target, edited_text, read_lists, write_config
from loopcaptain.protocol.store import StoreError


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
