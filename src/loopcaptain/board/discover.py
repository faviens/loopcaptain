"""Which loops the board shows: the repositories named in the config, read fresh on every request.

Every repository and every loop is a boundary: a folder the board may not enter, or a loop whose
files cannot be read or folded, is named with the reason and left out, and the rest is shown.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import yaml

from loopcaptain.board.command import is_hidden
from loopcaptain.board.copies import heard_of, is_plain, repos_of
from loopcaptain.protocol import store
from loopcaptain.protocol.models import FOLDER, Manifest, now
from loopcaptain.protocol.signing import hand_out, read_board_keys, untrusted_ids
from loopcaptain.protocol.state import LoopState, fold
from loopcaptain.protocol.store import Problem, StoreError

log = logging.getLogger("loopcaptain.discover")

#: Where the config is looked for, first hit wins. The file names this laptop's folders, so it is
#: never committed (`*.local.yaml` is ignored).
CONFIG_ENV = "LOOPCAPTAIN_CONFIG"
CONFIG_NAMES = ("loopcaptain.local.yaml",)
USER_CONFIG = Path("~/.config/loopcaptain/config.yaml")
#: Git's own small files (`HEAD`, a worktree's `.git` and `gitdir`) are one line; no more is read.
GIT_FILE_BYTES = 4096
#: A longer name than this is not shown as a branch.
MAX_BRANCH_CHARS = 200
BRANCH_REF = "ref: refs/heads/"
DEMO_FOLDER = "demo"
MACHINES_KEY = "machines"


@dataclass(frozen=True)
class Config:
    """`roots`: folders whose direct sub-folders are repositories. `repos`: single repositories.
    `hidden`: loop folders (`<repository>/.loops/<loop-id>`) the person took off the first page."""

    roots: tuple[Path, ...] = ()
    repos: tuple[Path, ...] = ()
    source: Path | None = None
    hidden: tuple[Path, ...] = ()
    #: The other machines whose loops are shown from their copies, by the names `ssh` reaches
    #: them under. Read from the person's own config whichever file names the folders.
    machines: tuple[str, ...] = ()


@dataclass(frozen=True)
class Repo:
    key: str  # unique on the board: the main checkout's folder name unless two repositories share it
    path: Path  # of worktrees of one repository, the one whose `.loops` was written last
    others: tuple[Path, ...] = ()  # the other worktrees of the same repository that have `.loops`
    #: The machine this repository's loops run on, "" for this one. `path` is then the copy the
    #: sync keeps: read like any repository, and nothing in it is ever started here.
    machine: str = ""


def git_common_dir(path: Path) -> Path:
    """The `.git` folder a checkout shares with its worktrees, read from disk without running git.

    A worktree's `.git` is a file, `gitdir: <common>/worktrees/<name>`; a main checkout's is the folder
    itself. The file is only a claim, written inside the watched folder: it counts when the
    repository it names lists this folder back, in `<common>/worktrees/<name>/gitdir`. Anything
    else (no git, an unreadable file, a claim that is not returned) stands for itself, so one
    folder cannot put itself in another repository's place on the board.
    """
    own = own_git_dir(path)
    if own is not None:
        return own.resolve()
    git_dir = worktree_git_dir(path)
    return git_dir.parent.parent if git_dir is not None else path.resolve()


LOOP_FILES = ("loop.json", "events.jsonl", "inbox.jsonl")


def loop_written(path: Path, loop_id: str, names: tuple[str, ...] = LOOP_FILES) -> int:
    """When one loop's files in one checkout were last written, in nanoseconds; 0 if never."""
    stamps = [0]
    for name in names:
        try:
            stamps.append((path / FOLDER / loop_id / name).lstat().st_mtime_ns)
        except OSError:
            continue
    return max(stamps)


def loop_ran(path: Path, loop_id: str) -> tuple[int, int]:
    """How lately a loop ran in a checkout: by its log first, which only the loop writes. A
    checkout or a pull rewrites `loop.json` in a worktree the loop does not run in."""
    return loop_written(path, loop_id, ("events.jsonl",)), loop_written(path, loop_id)


def last_written(path: Path) -> int:
    """When anything in a repository's `.loops` was last written, in nanoseconds; 0 if never."""
    return max([0, *(loop_written(path, loop_id) for loop_id in store.loop_ids(path))])


def one_per_repository(paths: list[Path]) -> list[tuple[Path, tuple[Path, ...], Path]]:
    """Worktrees of one repository become one entry: the last written, the others beside it, and
    the folder the repository is named after, which is the same whichever of them wrote last."""
    groups: dict[Path, list[Path]] = {}
    for path in paths:
        groups.setdefault(git_common_dir(path), []).append(path)
    grouped = []
    for common, members in groups.items():
        ordered = sorted(members, key=last_written, reverse=True)
        named = common.parent if common.name == ".git" else min(members)
        grouped.append((ordered[0], tuple(ordered[1:]), named))
    return grouped


def loops_of(repo: Repo) -> list[tuple[Repo, str]]:
    """Every loop of a repository, each with the checkout to read it from: of the worktrees that
    hold the loop, the one that wrote it last. A loop that lives in one worktree only is listed
    whichever worktree was written last."""
    homes: dict[str, Path] = {}
    for path in (repo.path, *repo.others):
        for loop_id in store.loop_ids(path):
            held = homes.get(loop_id)
            if held is None or loop_ran(path, loop_id) > loop_ran(held, loop_id):
                homes[loop_id] = path
    everywhere = (repo.path, *repo.others)
    return [
        (replace(repo, path=home, others=tuple(path for path in everywhere if path != home)), loop_id)
        for loop_id, home in sorted(homes.items())
    ]


@dataclass(frozen=True)
class LoopView:
    """One loop as the board shows it: where it lives, where it stands, and what could not be read."""

    repo: Repo
    loop_id: str
    state: LoopState | None
    problems: tuple[Problem, ...] = ()
    error: str = ""
    #: The person hid this loop: it is read and steered as any other, and left off the first page.
    hidden: bool = False

    @property
    def title(self) -> str:
        return (self.state.manifest.title if self.state else "") or self.loop_id


def put_aside(config: Config, repo: Repo, loop_id: str) -> bool:
    """Whether the config lists this loop as hidden. A loop is the same loop in every worktree of
    its repository, so the entry is matched by the repository it belongs to, not by its folder."""
    named = [entry for entry in config.hidden if entry.name == loop_id and entry.parent.name == FOLDER]
    if not named:
        return False
    home = git_common_dir(repo.path)
    return any(git_common_dir(entry.parent.parent) == home for entry in named)


def config_in_use(cwd: Path | None = None) -> Path | None:
    """The config file a board started in `cwd` reads, or None where there is none yet.

    The file `LOOPCAPTAIN_CONFIG` names must exist: a mistyped path is an error, not a quiet
    fall back to another list of repositories.
    """
    named = os.environ.get(CONFIG_ENV)
    if named:
        path = Path(named).expanduser()
        if not path.is_file():
            raise StoreError(
                f"{CONFIG_ENV} names {path}, which is not a file. "
                f"Correct the path, unset the variable, or let `loopcaptain watch <folder>` create it"
            )
        return path
    candidates = [(cwd or Path.cwd()) / name for name in CONFIG_NAMES] + [USER_CONFIG.expanduser()]
    return next((path for path in candidates if path.is_file()), None)


def own_config() -> Path | None:
    """The config that is the person's own and no checkout's: the file `LOOPCAPTAIN_CONFIG` names,
    else the one in their config folder; None where there is none.

    What may send something off the machine, and who may steer from a chat, is read from this
    file alone. A config beside the working folder comes with a checkout, and one a repository
    ships must not be able to say where the words of every watched loop go or whose chat is heard.
    """
    if os.environ.get(CONFIG_ENV):
        return config_in_use()
    path = USER_CONFIG.expanduser()
    return path if path.is_file() else None


def load_config(cwd: Path | None = None) -> Config:
    path = config_in_use(cwd)
    if path is not None:
        return replace(parse_config(path), machines=named_machines())
    # No config yet: show the example loop if `make demo` has written it, so a fresh clone shows something.
    demo = (cwd or Path.cwd()) / DEMO_FOLDER
    return Config(repos=(demo.resolve(),) if demo.is_dir() else (), machines=named_machines())


def named_machines() -> tuple[str, ...]:
    """The machines of the person's own config, each once, in the order written.

    From that file alone, as the `notify` address is: a config that comes with a checkout must
    not be able to make the sync contact a host. An entry that is no plain name is passed over:
    one bad line must not blank the board."""
    path = own_config()
    if path is None:
        return ()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        log.debug("%s: %s", path.name, unparsed(error))
        return ()
    listed = data.get(MACHINES_KEY) if isinstance(data, dict) else None
    if not isinstance(listed, list):
        return ()
    plain = [name for name in listed if is_plain(name)]
    if len(plain) < len(listed):
        log.warning(
            "%s: %d entry(ies) under `machines` are no plain host name", path.name, len(listed) - len(plain)
        )
    return tuple(dict.fromkeys(plain))


def parse_config(path: Path) -> Config:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        # ValueError: bytes that are not UTF-8 text. RecursionError: nesting deeper than the parser goes.
        raise StoreError(f"{path.name}: {unparsed(error)}") from None
    if not isinstance(data, dict):
        raise StoreError(f"{path.name}: expected `roots:` and `repos:` lists")

    def paths(key: str) -> tuple[Path, ...]:
        value = data.get(key) or []
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise StoreError(f"{path.name}: `{key}` must be a list of paths")
        try:
            return tuple((path.parent / Path(item).expanduser()).resolve() for item in value)
        except (OSError, ValueError) as error:
            # ValueError: a path with a null character, which no file system takes.
            raise StoreError(f"{path.name}: `{key}`: {error}") from error

    return Config(roots=paths("roots"), repos=paths("repos"), source=path, hidden=paths("hidden"))


@dataclass(frozen=True)
class Unreadable:
    """A folder the config names, or one under a `roots:` folder, that the board could not look into."""

    path: Path
    message: str


def unparsed(error: BaseException) -> str:
    """Why a config could not be read, without a word of it: the parser's own text quotes the line
    it stopped at, which may be the `notify` address. Only the place is said."""
    if not isinstance(error, yaml.YAMLError):
        return reason(error)
    mark = getattr(error, "problem_mark", None)
    return f"not valid YAML at line {mark.line + 1}, column {mark.column + 1}" if mark else "not valid YAML"


def reason(error: BaseException) -> str:
    """Why something could not be read, in a few words: the system's own text for a file error."""
    if isinstance(error, OSError) and error.strerror:
        return error.strerror
    return str(error) if isinstance(error, StoreError) else f"{type(error).__name__}: {error}"


def has_loops(path: Path) -> bool:
    """Whether a folder holds a `.loops` folder whose loops can be listed; raises if it cannot be told."""
    try:
        # `stat`, not `is_dir`: from Python 3.14 `is_dir` answers False for a folder it may not
        # enter, and such a folder must be named, not passed over.
        mode = (path / FOLDER).stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not stat.S_ISDIR(mode):
        return False
    store.loop_ids(path)
    return True


def candidates(config: Config) -> tuple[list[Path], list[Unreadable]]:
    """The folders the config leads to, and those among them the board may not enter."""
    listed: list[Path] = []
    unreadable: list[Unreadable] = []
    for root in (*config.roots, *(repos_of(name) for name in config.machines)):
        try:
            listed.extend(sorted(root.iterdir()) if root.is_dir() else [])
        except OSError as error:
            unreadable.append(Unreadable(root, reason(error)))
    return list(dict.fromkeys([*listed, *config.repos])), unreadable


def survey(config: Config) -> tuple[list[Path], list[Unreadable]]:
    """Every configured folder with loops the board can list, and every folder it could not look into."""
    listed, unreadable = candidates(config)
    found: list[Path] = []
    for path in listed:
        try:
            if has_loops(path):
                found.append(path)
        except Exception as error:
            # The boundary of one repository: whatever its files make the reader raise, the
            # folder is named with the reason and every other repository is still shown. The
            # page says it on every request, so the log only notes it for debugging.
            log.debug("cannot read %s: %s", path, reason(error))
            unreadable.append(Unreadable(path, reason(error)))
    return found, unreadable


def unreadable_folders(config: Config) -> list[Unreadable]:
    return survey(config)[1]


def find_repos(config: Config) -> list[Repo]:
    """Every configured repository that has a `.loops` folder, each once, in a stable order."""
    found, _ = survey(config)
    grouped = one_per_repository(found)
    copies = {repos_of(name): name for name in config.machines}
    machines = [copies.get(named.parent, "") for _, _, named in grouped]
    # A copy is called after its machine, always, so a machine never renames a local repository.
    names = [named.name for (_, _, named), machine in zip(grouped, machines, strict=True) if not machine]
    keys = [
        safe_key(
            f"{machine}.{named.name}"
            if machine
            else (named.name if names.count(named.name) == 1 else f"{named.parent.name}.{named.name}")
        )
        for (_, _, named), machine in zip(grouped, machines, strict=True)
    ]
    # Two repositories whose folder and parent folder are called the same still get an address
    # each: the later one by path takes a number.
    taken: dict[str, int] = {}
    numbered: dict[Path, str] = {}
    for key, named in sorted(
        zip(keys, (named for _, _, named in grouped), strict=True), key=lambda pair: pair[1]
    ):
        taken[key] = taken.get(key, 0) + 1
        numbered[named] = key if taken[key] == 1 else f"{key}-{taken[key]}"
    return [
        Repo(key=numbered[named], path=path, others=others, machine=machine)
        for (path, others, named), machine in zip(grouped, machines, strict=True)
    ]


def safe_key(name: str) -> str:
    """A repository key is a URL part: anything else in a folder name becomes a dash."""
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in name) or "repo"


def give_its_key(folder: Path) -> None:
    """A loop the board has seen can check its inbox from the first line; a page still shows where
    the key folder cannot be written."""
    keys = read_board_keys()
    try:
        if keys is not None:
            hand_out(keys, folder)
    except OSError as error:
        log.warning("the key of %s cannot be written: %s", folder, error)


def untrusted_there(repo: Repo, loop_id: str) -> frozenset[str]:
    """The inbox lines of a copy that the loop's own machine does not trust.

    A line is signed with a key of the machine the loop runs on, so that machine judges it and
    the sync brings its verdict along. A line the machine does not hold yet is one this board
    wrote into the copy: the copy lies in the person's own state folder, where no watched agent
    writes."""
    listed = heard_of(repo.machine).loop(repo.path.name, loop_id).get("untrusted")
    return frozenset(str(item) for item in listed) if isinstance(listed, list) else frozenset()


def load_loop(
    repo: Repo,
    loop_id: str,
    at: datetime | None = None,
    process_alive: bool = False,
    *,
    keep_later: bool = False,
) -> LoopView:
    """One loop as it stands now, or with `at` as it stood then: what the loop and the person
    wrote after that moment is left out. With `keep_later` nothing is left out and `at` is only
    the moment the state is read at, as the pages read it at the clock's time."""
    try:
        manifest = store.read_manifest(repo.path, loop_id)
        events, event_problems = store.read_events(repo.path, loop_id)
        inbox, inbox_problems = store.read_inbox(repo.path, loop_id)
        if at is not None and not keep_later:
            events = [event for event in events if event.ts <= at]
            inbox = [entry for entry in inbox if entry.ts <= at]
        folder = store.loop_dir(repo.path, loop_id)
        if repo.machine:
            untrusted = untrusted_there(repo, loop_id)
        else:
            give_its_key(folder)  # first: it lists the lines an inbox held before the loop had a key
            untrusted = untrusted_ids(inbox, loop_id, folder)
        state = fold(manifest, events, inbox, at or now(), process_alive, untrusted)
    except StoreError as error:
        return LoopView(repo, loop_id, None, error=str(error))
    except Exception as error:
        # The boundary of one loop: whatever its files make the reader or the fold raise, this
        # loop shows as unreadable with the reason and every other loop is still shown.
        log.debug("cannot show %s in %s: %s", loop_id, repo.path, reason(error))
        return LoopView(repo, loop_id, None, error=f"cannot be read: {reason(error)}")
    return LoopView(repo, loop_id, state, (*event_problems, *inbox_problems))


def load_all(config: Config) -> list[LoopView]:
    return [load_loop(home, loop_id) for repo in find_repos(config) for home, loop_id in loops_of(repo)]


def find_repo(config: Config, repo_key: str, loop_id: str) -> Repo | None:
    """The repository behind a URL if it lists this loop, readable or not."""
    return next(
        (
            home
            for repo in find_repos(config)
            if repo.key == repo_key
            for home, held in loops_of(repo)
            if held == loop_id
        ),
        None,
    )


def find_loop(config: Config, repo_key: str, loop_id: str) -> tuple[Repo, Manifest] | None:
    """The repository and manifest behind a URL, or None. Only configured repositories are reachable."""
    repo = find_repo(config, repo_key, loop_id)
    if repo is None:
        return None
    try:
        return repo, store.read_manifest(repo.path, loop_id)
    except Exception as error:
        log.debug("cannot read the manifest of %s in %s: %s", loop_id, repo.path, reason(error))
        return None


def git_file(path: Path) -> str:
    """The first line of one of git's small files, as a watched folder holds it: untrusted.

    Opened without following a link and without waiting, and only if it is a plain file: a pipe
    in the place of `.git` or `HEAD` would hold every page that reads it. Raises `OSError`,
    `UnicodeDecodeError` or `IndexError` where there is no such line.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path.name} is not a file")
        return handle.read(GIT_FILE_BYTES).decode("utf-8").splitlines()[0]


def own_git_dir(path: Path) -> Path | None:
    """A checkout's `.git` folder, if it is a folder of its own and no link to another one."""
    dot_git = path / ".git"
    return dot_git if not dot_git.is_symlink() and dot_git.is_dir() else None


def worktree_git_dir(path: Path) -> Path | None:
    """The folder a worktree's `.git` file names, if the repository it names lists the worktree back."""
    dot_git = path / ".git"
    try:
        first = git_file(dot_git)
        if not first.startswith("gitdir:"):
            return None
        gitdir = (path / first.removeprefix("gitdir:").strip()).resolve()
        back = git_file(gitdir / "gitdir").strip()
        returned = gitdir.parent.name == "worktrees" and (gitdir / back).resolve() == dot_git.resolve()
    except (OSError, IndexError, UnicodeDecodeError, ValueError):
        return None
    return gitdir if returned else None


def git_branch(repo: Path) -> str:
    """The checked-out branch, read from the checkout's `HEAD` file; "" where there is none to name
    (no repository, a detached head, a worktree its repository does not list back) or where the
    name is too long or holds characters that do not show.

    Read from disk: the board runs nothing but `commands.start`, and running `git` in a watched
    folder would run whatever that folder's git config names.
    Only the folder's own `.git` is read: a watched folder inside a larger checkout (the example
    loop in `demo/`) shows no branch, since the board reads nothing outside the folders it watches.
    """
    git_dir = own_git_dir(repo) or worktree_git_dir(repo)
    if git_dir is None:
        return ""
    try:
        head = git_file(git_dir / "HEAD").strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return ""
    branch = head.removeprefix(BRANCH_REF) if head.startswith(BRANCH_REF) else ""
    return "" if len(branch) > MAX_BRANCH_CHARS or any(is_hidden(char) for char in branch) else branch


def config_target() -> Path:
    """The config `watch` and `unwatch` edit: the one `LOOPCAPTAIN_CONFIG` names, else the user's."""
    named = os.environ.get(CONFIG_ENV)
    return Path(named).expanduser() if named else USER_CONFIG.expanduser()


def as_written(path: Path) -> str:
    """A path as it goes into the config: absolute, the home folder as `~`."""
    resolved = path.expanduser().resolve()
    try:
        return f"~/{resolved.relative_to(Path.home())}"
    except ValueError:
        return str(resolved)


LISTS = ("roots", "repos", "hidden")


def read_lists(target: Path) -> tuple[str, dict[str, object]]:
    """The config `watch` edits, as text and as data; both empty where there is no file yet."""
    if not target.is_file():
        return "", {}
    try:
        text = target.read_text(encoding="utf-8")
        loaded = yaml.safe_load(text) or {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        raise StoreError(
            f"{target}: cannot be read as a config, nothing was written ({unparsed(error)})"
        ) from None
    if not isinstance(loaded, dict) or not all(isinstance(loaded.get(key) or [], list) for key in LISTS):
        raise StoreError(f"{target}: expected `roots:` and `repos:` lists; nothing was written")
    return text, loaded


def same_place(target: Path, item: object, path: Path) -> bool:
    """Whether a config entry, however it was written, names this folder."""
    try:
        return (target.parent / Path(str(item)).expanduser()).resolve() == path.expanduser().resolve()
    except (OSError, ValueError):
        return False


def block_of(lines: list[str], key: str) -> tuple[int, list[int]] | None:
    """Where a top-level list starts and which lines are its items, for a list written one item
    per line; None where the key is missing or written another way."""
    heads = [n for n, line in enumerate(lines) if re.fullmatch(rf"{key}:\s*(\[\s*\])?\s*(#.*)?\n?", line)]
    if len(heads) != 1:
        return None
    items = []
    for number in range(heads[0] + 1, len(lines)):
        line = lines[number]
        if re.match(r"\s*-\s", line):
            items.append(number)
        elif line.strip() and not line.lstrip().startswith("#"):
            break
    return heads[0], items


def edited_text(text: str, key: str, *, add: str | None = None, drop: int | None = None) -> str | None:
    """The config's text with one entry added to a list or its `drop`-th entry taken out, every
    other line and comment as it was; None where the list is not written one item per line."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    found = block_of(lines, key)
    if drop is not None:
        if found is None or drop >= len(found[1]):
            return None
        del lines[found[1][drop]]
        return "".join(lines)
    item = yaml.safe_dump([add], default_flow_style=False, allow_unicode=True)
    if found is None:
        return (
            None
            if re.search(rf"^{key}\s*:", text, re.MULTILINE)
            else "".join([*lines, f"{key}:\n", f"  {item}"])
        )
    head, items = found
    lines[head] = re.sub(r":\s*\[\s*\]", ":", lines[head])
    indent = re.match(r"\s*", lines[items[-1]]).group() if items else "  "  # type: ignore[union-attr]
    lines.insert((items[-1] if items else head) + 1, f"{indent}{item}")
    return "".join(lines)


def edit_config(path: Path, *, add: tuple[str, str] | None = None, remove: str | None = None) -> list[str]:
    """Add `(key, path)` to the config or remove a folder from both lists; returns what changed,
    in words. The file keeps its comments and its other lines; an entry is found by the folder it
    names, however it was written."""
    target = config_target()
    text, loaded = read_lists(target)
    data = {key: list(loaded.get(key) or []) for key in LISTS}  # type: ignore[call-overload]
    changes: list[str] = []
    if add is not None:
        key, entry = add
        if any(same_place(target, item, path) for item in data[key]):
            return [f"{entry} is already under {key}"]
        edited = edited_text(text, key, add=entry)
        data[key].append(entry)
        changes.append(f"added {entry} to {key}")
        text = edited if edited is not None and lists_of(edited) == data else ""
    if remove is not None:
        for key in LISTS:
            for index in reversed([n for n, item in enumerate(data[key]) if same_place(target, item, path)]):
                changes.append(f"removed {data[key].pop(index)} from {key}")
                edited = edited_text(text, key, drop=index) if text else None
                text = edited if edited is not None and lists_of(edited) == data else ""
        if not changes:
            return [f"{remove} is not in {target}"]
    # Written anew, without its comments, only where the lists were not one item per line.
    write_config(target, text or yaml.safe_dump({**loaded, **data}, sort_keys=False))
    return [f"{target}: {change}" for change in changes]


def write_config(target: Path, text: str) -> None:
    """Put a config's new text in its place: beside it first and moved in, so a write that stops
    half-way leaves the config a person wrote whole."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        draft = target.with_name(f"{target.name}.tmp")
        # A config that is the user's alone stays so: it may hold the `notify` address. The draft
        # is never wider than the file it replaces; a new file gets what the user's mask gives.
        mode = stat.S_IMODE(target.stat().st_mode) if target.is_file() else None
        draft.unlink(missing_ok=True)
        descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if mode is not None:
                os.fchmod(descriptor, mode)
            handle.write(text)
        os.replace(draft, target)
    except OSError as error:
        raise StoreError(f"{target}: cannot be written ({reason(error)})") from error


def lists_of(text: str) -> dict[str, list[object]] | None:
    """The two lists a config text holds, or None where it no longer reads as a config."""
    try:
        loaded = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(loaded, dict):
        return None
    return {key: list(loaded.get(key) or []) for key in LISTS}
