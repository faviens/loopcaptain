"""Where the board keeps what is its own: the state folder, and in it the copies of other machines' loops.

Below `discover` and `steer`, which both need the place: what the folder holds decides which
command runs without a tick, which process "End" signals and which loops of other machines show.
"""

from __future__ import annotations

import os
from pathlib import Path

STATE_ENV = "LOOPCAPTAIN_STATE"
XDG_STATE_ENV = "XDG_STATE_HOME"
STATE_FOLDER = "loopcaptain"
USER_STATE = Path("~/.local/state")
MACHINES_FOLDER = "machines"


def state_home() -> Path:
    """Where the board keeps its records: the folder `LOOPCAPTAIN_STATE` names, else the user's own
    state folder (`$XDG_STATE_HOME/loopcaptain`, else `~/.local/state/loopcaptain`)."""
    named = os.environ.get(STATE_ENV)
    if named:
        return Path(named).expanduser()
    base = os.environ.get(XDG_STATE_ENV)
    # The XDG text says a relative path there is to be ignored.
    root = Path(base) if base and Path(base).is_absolute() else USER_STATE.expanduser()
    return root / STATE_FOLDER


def machines_home() -> Path:
    """The folder that holds, per named machine, the copy of its loops and what it last answered."""
    return state_home() / MACHINES_FOLDER
