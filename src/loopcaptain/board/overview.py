"""The first page: loops grouped by repository, and the filters over them."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from loopcaptain.board.command import is_hidden
from loopcaptain.board.copies import heard_of
from loopcaptain.board.discover import (
    LoopView,
    Repo,
    git_branch,
)
from loopcaptain.board.filters import place
from loopcaptain.protocol.models import now
from loopcaptain.protocol.state import no_progress_signs


@dataclass(frozen=True)
class Project:
    """One repository on the first page, with the loops that live in it."""

    repo: Repo
    place: str
    branch: str
    views: tuple[LoopView, ...]
    #: The repository's own name: the folder of its main checkout, also when the loop runs in a
    #: worktree of it elsewhere. `worktree` is that worktree's folder, "" for the main checkout.
    name: str = ""
    worktree: str = ""
    #: The machine the loops run on, "" for this one; `place` and `branch` are then that machine's.
    machine: str = ""

    @property
    def waiting(self) -> int:
        return sum(1 for view in self.views if view.state and view.state.question)


#: The most a row says of a goal or a next step: a loop may write pages into either.
TOWARD_CHARS = 300


@dataclass(frozen=True)
class Toward:
    """What a loop works toward, as a row says it: each text on one line, "" where the loop gave none."""

    goal: str = ""
    next: str = ""


def toward(view: LoopView) -> Toward:
    """The first line of the loop's goal, and what its last finished round said comes next.

    An earlier round's `next` is not carried on: the last finished round is the one that knows.
    Each text is cut at `TOWARD_CHARS`, with an ellipsis; the loop's page has all of it."""
    state = view.state
    if state is None:
        return Toward()
    lines = [" ".join(line.split()) for line in state.manifest.brief.goal.splitlines()]
    finished = [round_ for round_ in state.rounds if not round_.running]
    return Toward(
        goal=cut(next((line for line in lines if line), "")),
        next=cut(" ".join(finished[-1].next.split())) if finished else "",
    )


def cut(text: str) -> str:
    return text if len(text) <= TOWARD_CHARS else text[: TOWARD_CHARS - 1].rstrip() + "…"


def main_checkout(folder: Path) -> Path:
    """The main checkout a folder belongs to: itself, or for a worktree the one it was added from.

    Read from the worktree's `.git` file (`gitdir: <main>/.git/worktrees/<name>`), so nothing runs."""
    marker = folder / ".git"
    try:
        if not marker.is_file():
            return folder
        pointer = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return folder
    if not pointer.startswith("gitdir:"):
        return folder
    gitdir = Path(pointer.removeprefix("gitdir:").strip())
    if not gitdir.is_absolute():
        gitdir = (folder / gitdir).resolve()
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent
    return folder


def projects_of(views: list[LoopView]) -> list[Project]:
    """The loops grouped by repository, a repository where its first loop stands in `views`."""
    grouped: dict[str, list[LoopView]] = {}
    for view in views:
        grouped.setdefault(view.repo.key, []).append(view)
    projects = []
    for found in grouped.values():
        folder = found[0].repo.path
        if found[0].repo.machine:
            projects.append(project_there(found))
            continue
        main = main_checkout(folder)
        worktree = folder.name if main.name != folder.name else ""
        projects.append(
            Project(found[0].repo, place(folder), git_branch(folder), tuple(found), main.name, worktree)
        )
    return projects


def project_there(found: list[LoopView]) -> Project:
    """A repository on another machine: where it lies there and which branch it is on, as that
    machine said when it last answered."""
    repo = found[0].repo
    told = heard_of(repo.machine).loop(repo.path.name, found[0].loop_id)
    branch = str(told.get("branch") or "")
    shown = "" if any(is_hidden(char) for char in branch) else branch
    return Project(repo, str(told.get("path") or ""), shown, tuple(found), repo.path.name, "", repo.machine)


def repeated_ids(pairs: Iterable[tuple[str, str]]) -> dict[str, tuple[str, ...]]:
    """Each loop id more than one watched repository uses, with those repositories' keys in order.

    `pairs` is (repository key, loop id). The board tells such loops apart by folder; the person
    may not, and a loop with an earlier helper takes lines signed with the key every loop shares."""
    where: dict[str, dict[str, None]] = {}
    for repo_key, loop_id in pairs:
        where.setdefault(loop_id, {})[repo_key] = None
    return {loop_id: tuple(repos) for loop_id, repos in where.items() if len(repos) > 1}


def repeated_on_a_machine(found: Iterable[tuple[str, str, str]]) -> dict[str, tuple[str, ...]]:
    """`repeated_ids` machine by machine: `found` is (machine, repository key, loop id). The same
    repository on two machines has the same loop ids, and its loops are told apart by the machine's
    name on every page."""
    by_machine: dict[str, list[tuple[str, str]]] = {}
    for machine, repo_key, loop_id in found:
        by_machine.setdefault(machine, []).append((repo_key, loop_id))
    repeated: dict[str, tuple[str, ...]] = {}
    for pairs in by_machine.values():
        for loop_id, keys in repeated_ids(pairs).items():
            repeated[loop_id] = (*repeated.get(loop_id, ()), *keys)
    return repeated


#: Statuses that are over; the overview folds them away unless asked.
FINISHED = frozenset({"done", "stopped"})


def filter_views(
    views: list[LoopView], text: str, statuses: frozenset[str], *, show_finished: bool
) -> tuple[list[LoopView], int]:
    """The loops the table shows, and how many finished ones were folded away. No status is every status."""
    needle = text.strip().lower()

    def status_of(view: LoopView) -> str:
        return view.state.status if view.state else "failed"

    def matches(view: LoopView) -> bool:
        haystack = f"{view.title} {view.loop_id} {view.repo.key}".lower()
        if view.state:
            haystack += " " + view.state.manifest.brief.goal.lower()
        return (not needle or needle in haystack) and (not statuses or status_of(view) in statuses)

    picked = [view for view in views if matches(view)]
    if show_finished or statuses & FINISHED:
        return picked, 0
    kept = [view for view in picked if status_of(view) not in FINISHED]
    return kept, len(picked) - len(kept)


#: Statuses that mean a loop has stopped short or broken: the person should look.
TROUBLE = frozenset({"stalled", "failed", "capped"})


def needs_look(view: LoopView) -> bool:
    """A loop the person should look at: stalled, failed or capped, or going round without progress.

    A loop the person paused is none of these, however long it is silent."""
    if view.state is None:
        return True
    status = view.state.status
    if status in TROUBLE:
        return True
    if status == "paused":
        return False  # it stands still because the person said so
    return status not in FINISHED and bool(no_progress_signs(view.state))


#: The groups the first page sorts loops into, each loop into exactly one, in this order of
#: precedence: what waits for the person, what needs a look, what runs, what rests, what is over.
GROUPS = {
    "waiting": "waiting for you",
    "look": "needs a look",
    "running": "running",
    "idle": "idle",
    "finished": "finished",
    "old": "quiet for weeks",
    "hidden": "hidden",
}
#: The groups the first page leaves out until one of them is asked for.
APART = frozenset({"hidden"})
#: A loop that stalled or failed and has written nothing for this long is no alarm any more: it
#: stays listed, marked old, and leaves the count of loops that need a look.
OLD_AFTER = timedelta(days=14)


def is_old(view: LoopView, at: datetime | None = None) -> bool:
    """Whether a loop that stopped short did so long ago: stalled or failed, and silent for weeks."""
    state = view.state
    if state is None or state.status not in ("stalled", "failed") or state.last_event is None:
        return False
    return (at or now()) - state.last_event > OLD_AFTER


def group_of(view: LoopView) -> str:
    """The one group a loop belongs to on the first page."""
    if view.hidden:
        return "hidden"
    if view.state is None:
        return "look"
    if view.state.question:
        return "waiting"
    if is_old(view):
        return "old"
    if needs_look(view):
        return "look"
    if view.state.status in ("running", "sleeping"):
        return "running"
    if view.state.status in FINISHED:
        return "finished"
    return "idle"
