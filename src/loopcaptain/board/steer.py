"""Steering a loop from the board: the inbox, and starting the one command a loop declares.

The board runs nothing a browser typed. `start` runs `commands.start` from the loop's own
`loop.json`, split into arguments and run without a shell, in the repository root, with a
minimal environment: the board's own variables (keys, tokens) do not travel to a command a
watched repository wrote. The first start of a given command in a given repository needs the
person's tick, loop by loop; the hash of what they confirmed is kept in the state folder, with a
digest of each file the command names, so the page can say when one changed since. That folder is the
person's own (`state_home`), never one inside the folder the board happens to be started in: what
it holds decides which command runs without a tick and which process "End" signals.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from loopcaptain.board.command import named_files, read_command
from loopcaptain.board.copies import heard_of, requests_of
from loopcaptain.board.copies import waiting_there as waiting_for
from loopcaptain.board.discover import (
    Config,
    LoopView,
    Repo,
    find_repos,
    git_common_dir,
    load_loop,
    loops_of,
    put_aside,
    safe_key,
)
from loopcaptain.board.places import state_home as state_home  # its earlier home: importers keep working
from loopcaptain.protocol.models import Manifest, now
from loopcaptain.protocol.signing import KEY_ENV, board_keys, hand_out, key_path
from loopcaptain.protocol.store import StoreError, loop_dir

log = logging.getLogger("loopcaptain.steer")

MAX_PID = 2**31
LOG_TAIL_LINES = 30
LOG_TAIL_BYTES = 20_000
#: A loop's log above this size is put aside when the loop is started again; one earlier log is kept.
MAX_LOG_BYTES = 2_000_000
EARLIER_LOG_SUFFIX = ".1"
#: The only variables a started loop inherits from the board, beside the key's path (`minimal_env`).
PASSED_ENV = ("PATH", "HOME", "LANG", "TERM")
CONFIRMED_FILE = "confirmed.json"
PRIVATE_MODE = 0o600
PRIVATE_FOLDER_MODE = 0o700
#: How far two readings of the boot time may differ and still be the same boot.
BOOT_TOLERANCE_S = 120.0
#: How many hex digits of a repository's digest name its records: enough that two never meet.
DIGEST_CHARS = 16


def boot_time() -> float:
    """When this machine started, in epoch seconds, from the clock that counts since boot.

    A pid recorded before a reboot can belong to another process now; comparing boot times
    tells the two apart without running anything (the board runs nothing but `commands.start`).
    """
    clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    return time.time() - time.clock_gettime(clock)


#: How far two readings of one process's start time may differ and still be the same process.
PROCESS_START_TOLERANCE_S = 2.0
#: macOS `sysctl` names: kern.proc.pid.<pid> answers a `kinfo_proc` for one process.
CTL_KERN, KERN_PROC, KERN_PROC_PID = 1, 14, 1
#: The size of macOS's `kinfo_proc` on 64-bit machines; its first field is the start time.
KINFO_PROC_SIZE = 648


def process_start_time(pid: int) -> float | None:
    """When a process began, in epoch seconds; None when it is gone or this system cannot say.

    Read from the kernel, not from `ps`: the board runs nothing but `commands.start`. A pid
    reused by a process started later has another start time, which tells the two apart."""
    if not reads_start_times():
        return None
    return darwin_start_time(pid) if sys.platform == "darwin" else linux_start_time(pid)


def linux_start_time(pid: int) -> float | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    ticks = start_ticks(stat)
    return None if ticks is None else boot_time() + ticks / os.sysconf("SC_CLK_TCK")


def start_ticks(stat: str) -> int | None:
    """Field 22 of a `/proc/<pid>/stat` line, the start in clock ticks after boot; None where the
    line cannot be read. The command name, field 2, may hold spaces and brackets: count from the
    last ")"."""
    try:
        return int(stat[stat.rindex(")") + 2 :].split()[19])
    except (ValueError, IndexError):
        return None


def darwin_start_time(pid: int) -> float | None:
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    name = (ctypes.c_int * 4)(CTL_KERN, KERN_PROC, KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(KINFO_PROC_SIZE)
    size = ctypes.c_size_t(KINFO_PROC_SIZE)
    if libc.sysctl(name, 4, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or size.value == 0:
        return None  # an unknown pid answers an empty buffer, not an error
    seconds = ctypes.c_long.from_buffer(buffer, 0).value
    micros = ctypes.c_int32.from_buffer(buffer, ctypes.sizeof(ctypes.c_long)).value
    return seconds + micros / 1_000_000


def minimal_env() -> dict[str, str]:
    """The environment a started loop gets: enough to find programs and its home, and the path that
    names the board's key folder, whether or not the board's own environment names it. A loop finds
    the key of its own folder there (`keys/`); an earlier helper reads the one key of its time."""
    passed = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
    return {**passed, KEY_ENV: str(key_path())}


def identity(repo: Repo) -> str:
    """What a repository is, for the board's records: the `.git` its worktrees share, else its folder.

    Two repositories of one name in different folders differ; worktrees of one repository, which
    the board shows as one, do not, so a record survives the board reading from another worktree.
    """
    return str(git_common_dir(repo.path))


def command_hash(repo: Repo, loop_id: str, command: str) -> str:
    """What a tick covers: this command, for this loop, in this repository. A second loop that
    declares the same command has not been read by the person and needs its own tick."""
    return hashlib.sha256(f"{repo.path.resolve()}\0{loop_id}\0{command}".encode()).hexdigest()


def write_private(path: Path, text: str) -> None:
    """Write a file only this user can read: the board's state names repositories and commands.

    Written whole beside its place, then moved into it: a second board, or this one stopped
    half-way, never leaves or reads half a file, which for the ticks would read as "none given".
    Two boards that tick at the same moment may still lose one tick; it is asked again.
    """
    private_folder(path.parent)
    draft = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def private_folder(path: Path) -> None:
    """Make the state folder, the user's alone; close one that was already there and open to others.

    `mkdir` sets the mode only of a folder it creates, so a folder made earlier (by hand, by an
    older board) would keep letting other accounts list which repositories and commands it names.
    """
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_FOLDER_MODE)
    try:
        if stat.S_IMODE(path.stat().st_mode) & ~PRIVATE_FOLDER_MODE:
            path.chmod(PRIVATE_FOLDER_MODE)
            log.info("closed %s to other accounts (mode 0700)", path)
    except OSError as error:
        log.warning("%s is open to other accounts and could not be closed: %s", path, error)


def same_process(pid: int, recorded_start: float | None) -> bool | None:
    """Whether `pid` is still the process that began at `recorded_start`; None where that cannot
    be told now. A record from before start times were kept answers as the pid alone does."""
    if recorded_start is None:
        return True
    now_start = process_start_time(pid)
    if now_start is None:
        return None
    return abs(now_start - recorded_start) < PROCESS_START_TOLERANCE_S


def reads_start_times() -> bool:
    return sys.platform == "darwin" or sys.platform.startswith("linux")


@dataclass(frozen=True)
class Process:
    pid: int
    command: str
    started: datetime
    alive: bool
    #: False where the pid is there but its start time could not be read: it may be another
    #: process, so it is shown as running and End refuses to signal it.
    confirmed: bool = True


def elsewhere(repo: Repo) -> str:
    """Why nothing is started or ended here for a copy: what `path` holds is another machine's
    loop, and its command belongs to that machine."""
    return f"this loop runs on {repo.machine}; nothing of it is started or ended on this machine"


def ask_there(repo: Repo, loop_id: str, do: str, command: str = "") -> None:
    """Ask the machine a loop runs on to start it or to end it: a small file the sync carries on
    its next turn. Nothing runs here. The far end starts only the command its own `loop.json`
    still declares, so `command` is the text the person read and ticked."""
    asked = now()
    wanted = {
        "do": do,
        "key": repo.path.name,
        "loop": loop_id,
        "command": command,
        "asked": asked.isoformat(),
    }
    name = f"{asked:%Y%m%dT%H%M%S}-{secrets.token_hex(4)}.json"
    write_private(requests_of(repo.machine) / name, json.dumps(wanted) + "\n")


def waiting_there(repo: Repo, loop_id: str) -> str:
    """What was asked of a loop's machine and not carried yet: "start", "end" or ""."""
    return waiting_for(repo.machine, repo.path.name, loop_id) if repo.machine else ""


def process_there(repo: Repo, loop_id: str) -> Process | None:
    """The process a loop's own machine last reported for it; None where it reported none."""
    told = heard_of(repo.machine).loop(repo.path.name, loop_id).get("process")
    try:
        if not isinstance(told, dict):
            return None
        pid = told["pid"]
        if not isinstance(pid, int) or isinstance(pid, bool) or not 1 < pid < MAX_PID:
            raise ValueError(f"{pid!r} is no pid")
        return Process(
            pid,
            str(told["command"]),
            datetime.fromisoformat(str(told["started"])),
            told.get("alive") is True,
            confirmed=told.get("confirmed") is True,
        )
    except (KeyError, ValueError, TypeError, OverflowError) as error:
        log.warning("unreadable process of %s on %s: %s", loop_id, repo.machine, error)
        return None


def printed_there(repo: Repo, loop_id: str) -> str:
    """The last lines the process of a loop on another machine printed, as that machine reported
    them at the last turn of the sync; "" where it reported none."""
    told = heard_of(repo.machine).loop(repo.path.name, loop_id).get("process")
    printed = told.get("printed") if isinstance(told, dict) else None
    if not isinstance(printed, str):
        return ""
    return "\n".join(printed[-LOG_TAIL_BYTES:].splitlines()[-LOG_TAIL_LINES:])


class Runner:
    """Starts loops and remembers them: in memory while the board runs, in a small file across restarts."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = state_dir or state_home()
        self.children: dict[str, subprocess.Popen[bytes]] = {}

    def name(self, repo: Repo, loop_id: str) -> str:
        """The file name of a loop's record and log: readable, and one per repository and loop."""
        # Both halves follow the identity, not `repo.key`: the key changes with the worktree the
        # board last read, and the record must not.
        shared = Path(identity(repo))
        label = safe_key(shared.parent.name if shared.name == ".git" else shared.name)
        digest = hashlib.sha256(str(shared).encode()).hexdigest()[:DIGEST_CHARS]
        return f"{label}-{digest}~{loop_id}"

    def record_path(self, repo: Repo, loop_id: str) -> Path:
        return self.state_dir / f"{self.name(repo, loop_id)}.json"

    def log_path(self, repo: Repo, loop_id: str) -> Path:
        return self.state_dir / f"{self.name(repo, loop_id)}.log"

    def confirmed(self) -> dict[str, dict[str, str]]:
        """Every ticked command by its hash, with the digests of the files it named when last started.

        A file of an older board, a plain list of hashes that did not name the loop, reads as
        empty: every command needs one tick again."""
        try:
            kept = json.loads((self.state_dir / CONFIRMED_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            log.warning("unreadable %s, every command needs a tick again: %s", CONFIRMED_FILE, error)
            return {}
        if not isinstance(kept, dict):
            return {}
        return {
            str(key): {str(name): str(digest) for name, digest in files.items()}
            for key, files in kept.items()
            if isinstance(files, dict)
        }

    def is_confirmed(self, repo: Repo, loop_id: str, command: str) -> bool:
        """Whether the person has started this exact command for this loop before."""
        return command_hash(repo, loop_id, command) in self.confirmed()

    def confirm(self, repo: Repo, loop_id: str, command: str, files: dict[str, str] | None = None) -> None:
        """Remember a start: the tick, and what the files the command names held, as read before
        the process began (`files`), else as they are now."""
        if files is None:
            files = named_files(repo.path, read_command(command).argv)
        kept = {**self.confirmed(), command_hash(repo, loop_id, command): files}
        write_private(self.state_dir / CONFIRMED_FILE, json.dumps(kept, sort_keys=True) + "\n")

    def changed_files(self, repo: Repo, loop_id: str, command: str) -> list[str]:
        """The files a ticked command names that differ from what the board last started: changed,
        gone, or newly there. Empty for a command that was never ticked."""
        before = self.confirmed().get(command_hash(repo, loop_id, command))
        if before is None:
            return []
        today = named_files(repo.path, read_command(command).argv)
        return sorted(name for name in before.keys() | today.keys() if before.get(name) != today.get(name))

    def process(self, repo: Repo, loop_id: str) -> Process | None:
        """The process the board last started for this loop, and whether it still runs. For a
        loop on another machine, the one that machine last reported."""
        if repo.machine:
            return process_there(repo, loop_id)
        try:
            record = json.loads(self.record_path(repo, loop_id).read_text(encoding="utf-8"))
            pid, command = int(record["pid"]), str(record["command"])
            if record.get("repo") != identity(repo):
                # One state folder serves every board of this user: a record made for another
                # repository is not this loop's.
                return None
            started = datetime.fromisoformat(str(record["started"]))
            if not 1 < pid < MAX_PID:
                # 0 and negative numbers name process groups, the board's own among them.
                raise ValueError(f"pid {pid} is not a process the board could have started")
            boot = record.get("boot")
            same_boot = boot is None or abs(float(boot) - boot_time()) < BOOT_TOLERANCE_S
            began = record.get("process_start")
            recorded_start = None if began is None else float(began)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.warning("unreadable process record for %s: %s", self.name(repo, loop_id), error)
            return None
        if not (same_boot and self.is_alive(self.name(repo, loop_id), pid)):
            return Process(pid, command, started, False)
        same = same_process(pid, recorded_start)
        return Process(pid, command, started, same is not False, confirmed=same is True)

    def is_alive(self, name: str, pid: int) -> bool:
        child = self.children.get(name)
        if child is not None and child.pid == pid:
            return child.poll() is None
        try:
            os.kill(pid, 0)  # after a board restart: asks only whether the pid exists
        except ProcessLookupError:
            return False
        except PermissionError:
            return False  # the pid now belongs to someone else's process
        return True

    def start(self, repo: Repo, manifest: Manifest) -> Process:
        if repo.machine:
            raise StoreError(elsewhere(repo))
        declared = read_command(manifest.commands.get("start", ""))
        if declared.problem:
            raise StoreError(declared.problem)
        command, argv = declared.text, list(declared.argv)
        current = self.process(repo, manifest.id)
        if current and current.alive:
            raise StoreError(f"already running (pid {current.pid})")
        private_folder(self.state_dir)
        # Its key lies where the loop looks before its first line: it reads no answer unchecked.
        hand_out(board_keys(), loop_dir(repo.path, manifest.id))
        self.put_aside_a_long_log(repo, manifest.id)
        started = now()
        descriptor = os.open(
            self.log_path(repo, manifest.id), os.O_WRONLY | os.O_CREAT | os.O_APPEND, PRIVATE_MODE
        )
        with os.fdopen(descriptor, "ab") as out:
            out.write(f"\n$ {command}   ({started:%Y-%m-%d %H:%M} UTC)\n".encode())
            out.flush()
            try:
                child = subprocess.Popen(
                    argv,
                    cwd=repo.path,
                    env=minimal_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,  # its own group: closing the board does not kill the loop
                )
            except OSError as error:
                raise StoreError(f"could not start {argv[0]!r}: {error.strerror or error}") from error
        name = self.name(repo, manifest.id)
        self.children[name] = child
        record = {
            "pid": child.pid,
            "command": command,
            "started": started.isoformat(),
            "boot": boot_time(),
            "process_start": process_start_time(child.pid),
            "repo": identity(repo),
        }
        write_private(self.record_path(repo, manifest.id), json.dumps(record) + "\n")
        log.info("started %s: %s (pid %d)", name, command, child.pid)
        return Process(child.pid, command, started, True)

    def put_aside_a_long_log(self, repo: Repo, loop_id: str) -> None:
        """Keep what the started processes printed from growing start after start: a log over
        `MAX_LOG_BYTES` becomes the one earlier log, in the place of the one kept before.

        What one run prints is the loop's own: the process writes the file itself."""
        path = self.log_path(repo, loop_id)
        try:
            if path.stat().st_size > MAX_LOG_BYTES:
                os.replace(path, path.with_name(path.name + EARLIER_LOG_SUFFIX))
        except FileNotFoundError:
            return
        except OSError as error:
            log.warning("cannot put %s aside: %s", path.name, error)

    def kill(self, repo: Repo, loop_id: str) -> bool:
        """End the process the board started, and its children, now. The polite way is an inbox `stop`.

        False when no process group of that pid was left to signal: it had ended on its own."""
        if repo.machine:
            raise StoreError(elsewhere(repo))
        current = self.process(repo, loop_id)
        if not current or not current.alive:
            raise StoreError("nothing the board started is running")
        if not current.confirmed:
            raise StoreError(
                f"could not confirm that pid {current.pid} is still the process the board started; "
                "nothing was sent. End it from a terminal if it is"
            )
        try:
            os.killpg(current.pid, signal.SIGTERM)
        except ProcessLookupError:
            log.info("%s (pid %d) had already ended", self.name(repo, loop_id), current.pid)
            return False
        except PermissionError as error:
            raise StoreError(f"may not end pid {current.pid}") from error
        log.info("ended %s (pid %d)", self.name(repo, loop_id), current.pid)
        return True

    def log_tail(self, repo: Repo, loop_id: str) -> str:
        if repo.machine:
            return printed_there(repo, loop_id)
        path = self.log_path(repo, loop_id)
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - LOG_TAIL_BYTES))
                text = handle.read().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        except OSError as error:
            log.warning("cannot read %s: %s", path.name, error)
            return ""
        return "\n".join(text.splitlines()[-LOG_TAIL_LINES:])


def silent_machines(config: Config, at: datetime | None = None) -> frozenset[str]:
    """The named machines that were not heard from lately, or whose last turn failed."""
    heard = {name: heard_of(name) for name in config.machines}
    return frozenset(name for name, last in heard.items() if last.quiet(at) or last.error)


def views_to_tell(config: Config, runner: Runner, at: datetime | None = None) -> list[LoopView]:
    """The loops a notice may be about: `views_as_shown` without the loops of a machine that was
    not heard from lately. Those are shown as they last stood, and a status derived from a copy
    that stopped growing (stalled, a deadline run out) says nothing of the loop itself."""
    silent = silent_machines(config, at)
    return [view for view in views_as_shown(config, runner, at) if view.repo.machine not in silent]


def views_as_shown(config: Config, runner: Runner, at: datetime | None = None) -> list[LoopView]:
    """Every watched loop as the board shows it at `at`: a loop whose process the board started
    and which is alive reads as running, and a loop the config hides is marked hidden. The pages
    and the notifier both read the loops through this, so neither sees a status the other does not."""
    views = []
    for repo in find_repos(config):
        for home, loop_id in loops_of(repo):
            process = runner.process(home, loop_id)
            alive = bool(process and process.alive)
            view = load_loop(home, loop_id, at, process_alive=alive, keep_later=True)
            views.append(replace(view, hidden=put_aside(config, home, loop_id)))
    return views
