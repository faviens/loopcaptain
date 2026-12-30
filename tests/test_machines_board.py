"""The board over the copies: loops of other machines beside the local ones, and what stays local."""

from __future__ import annotations

import json
import time
import types
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loopcaptain.board.access import HOST
from loopcaptain.board.app import create_app
from loopcaptain.board.copies import folder_of, requests_of
from loopcaptain.board.discover import find_repos, load_config, load_loop
from loopcaptain.board.steer import Runner, views_as_shown, views_to_tell
from loopcaptain.machines.sync import turn
from loopcaptain.protocol import store
from loopcaptain.protocol.models import now
from loopcaptain.protocol.signing import board_keys, loop_key_file
from loopcaptain.protocol.store import StoreError
from tests.conftest import Far, name_files

COPY = "far.some-repo"


def let_in(client: TestClient) -> TestClient:
    session = client.app.state.session  # type: ignore[attr-defined]
    client.cookies.set(session.cookie_name, session.issue() or "")
    return client


@pytest.fixture
def board(far: Far, tmp_path: Path) -> TestClient:
    """A board on this machine after one turn of the sync with `far`."""
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    return let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))


def copy_repo() -> Path:
    return folder_of("far") / "repos" / "some-repo"


def rewrite_heard(change: dict[str, object]) -> None:
    path = folder_of("far") / "machine.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **change}), encoding="utf-8")


def far_repo(far: Far) -> Path:
    return far.root / "some-repo"


# ---- which repositories are shown ----


def test_the_config_as_loaded_names_the_machines(near: Path) -> None:
    assert load_config().machines == ("far",)


def test_a_copy_is_a_repository_of_its_machine(far: Far) -> None:
    turn("far", far.ask)

    (repo,) = find_repos(load_config())

    assert (repo.key, repo.machine, repo.path) == (COPY, "far", copy_repo())


def test_two_machines_and_this_one_each_show_a_repository_of_the_same_name(
    far: Far, near: Path, scan: Path
) -> None:
    near.write_text(f"machines:\n  - far\n  - other\nrepos:\n  - {scan}\n", encoding="utf-8")
    turn("far", far.ask)
    turn("other", far.ask)

    found = {repo.key: repo.machine for repo in find_repos(load_config())}

    assert found == {"some-repo": "", "far.some-repo": "far", "other.some-repo": "other"}


def test_a_machine_that_is_no_longer_named_is_no_longer_shown(far: Far, near: Path) -> None:
    turn("far", far.ask)
    near.write_text("machines: []\n", encoding="utf-8")

    assert find_repos(load_config()) == []


# ---- who judges a line ----


def copy_view(far: Far) -> object:
    turn("far", far.ask)
    (repo,) = find_repos(load_config())
    return load_loop(repo, "scan").state


def test_a_stop_the_machines_own_board_signed_counts_on_this_board(far: Far) -> None:
    board_keys()  # this machine has a secret of its own, which did not sign the line
    with far.there():
        store.append_inbox(far_repo(far), "scan", "stop", keys=board_keys())

    state = copy_view(far)

    assert state.stop_requested  # type: ignore[attr-defined]


def test_a_stop_nobody_signed_on_the_machine_does_not_count_here(far: Far) -> None:
    with far.there():
        board_keys()
        store.append_inbox(far_repo(far), "scan", "stop")

    state = copy_view(far)

    assert not state.stop_requested  # type: ignore[attr-defined]


def test_no_key_is_handed_out_for_a_copy(far: Far) -> None:
    board_keys()

    copy_view(far)

    assert not loop_key_file(copy_repo() / ".loops" / "scan").exists()


# ---- what runs where ----


def test_the_process_of_a_copy_is_the_one_its_machine_reports(far: Far, tmp_path: Path) -> None:
    turn("far", far.ask)
    (repo,) = find_repos(load_config())
    runner = Runner(tmp_path / "near-state")
    assert runner.process(repo, "scan") is None
    process = {"pid": 4242, "command": "run", "started": now().isoformat(), "alive": True, "confirmed": True}
    rewrite_heard({"loops": {"some-repo/scan": {"path": "/srv/some-repo", "process": process}}})

    found = runner.process(repo, "scan")

    assert found is not None and (found.pid, found.command, found.alive) == (4242, "run", True)


def declare_start(far: Far, command: str) -> None:
    manifest = far_repo(far) / ".loops" / "scan" / "loop.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "commands": {"start": command}}), encoding="utf-8")


def test_the_runner_starts_and_ends_nothing_for_a_copy(far: Far, tmp_path: Path) -> None:
    declare_start(far, "touch started-here")
    turn("far", far.ask)
    (repo,) = find_repos(load_config())
    runner = Runner(tmp_path / "near-state")
    manifest = store.read_manifest(repo.path, "scan")

    with pytest.raises(StoreError, match="runs on far"):
        runner.start(repo, manifest)
    with pytest.raises(StoreError, match="runs on far"):
        runner.kill(repo, "scan")

    assert not (repo.path / "started-here").exists() and not (far_repo(far) / "started-here").exists()
    assert not list((tmp_path / "near-state").glob("*.json"))


# ---- the pages ----


def test_the_first_page_names_the_machine_of_a_loop(board: TestClient) -> None:
    page = board.get("/").text

    assert f'href="http://{HOST}/loop/{COPY}/scan"' in page
    assert '<span class="machine"' in page and ">far</span>" in page


def test_a_board_without_machines_shows_no_machine(scan: Path, tmp_path: Path, near: Path) -> None:
    near.write_text(f"repos:\n  - {scan}\n", encoding="utf-8")
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/").text

    assert 'class="machine"' not in page and "Show machines" not in page and "Not heard from" not in page


def test_the_first_page_can_be_narrowed_to_one_machine(board: TestClient, near: Path, scan: Path) -> None:
    near.write_text(f"machines:\n  - far\nrepos:\n  - {scan}\n", encoding="utf-8")

    everywhere, there, here = (board.get(f"/{query}").text for query in ("", "?machine=far", "?machine=."))

    local, copy = "/loop/some-repo/scan", f"/loop/{COPY}/scan"
    assert local in everywhere and copy in everywhere
    assert local not in there and copy in there
    assert local in here and copy not in here
    assert 'aria-label="Show machines"' in everywhere and ">this machine</a>" in everywhere


def test_a_machine_heard_from_just_now_is_not_named_as_quiet(board: TestClient) -> None:
    assert "Not heard from lately" not in board.get("/").text


def test_a_machine_that_went_quiet_is_named_with_its_last_answer_and_the_reason(board: TestClient) -> None:
    rewrite_heard({"heard": (now() - timedelta(minutes=5)).isoformat(), "error": "Connection refused"})

    page = board.get("/").text

    assert "Not heard from lately" in page and "last answered 5 min ago" in page
    assert "Connection refused" in page and "loopcaptain machines sync" in page
    assert f"/loop/{COPY}/scan" in page  # its loops stay shown as they last stood


def test_a_named_machine_that_never_answered_is_named(near: Path, tmp_path: Path) -> None:
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))

    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/").text

    assert "Not heard from lately" in page and "never answered" in page


def test_an_open_first_page_reloads_when_a_machine_goes_quiet(board: TestClient) -> None:
    before = board.get("/pulse").text
    rewrite_heard({"heard": (now() - timedelta(minutes=5)).isoformat()})

    assert board.get("/pulse").text != before


def test_a_loops_page_says_which_machine_it_runs_on(board: TestClient) -> None:
    page = board.get(f"/loop/{COPY}/scan")

    assert page.status_code == 200
    assert "on <code>far</code>" in page.text and "Market scan" in page.text


def test_start_on_a_loops_page_runs_nothing_on_this_machine(far: Far, tmp_path: Path) -> None:
    declare_start(far, "touch started-here")
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))
    form = {"token": app.state.token, "command": "touch started-here", "confirm": "yes", "files": ""}

    sent = client.post(f"/loop/{COPY}/scan/start", data=form)

    assert sent.status_code == 303
    assert not (copy_repo() / "started-here").exists() and not (far_repo(far) / "started-here").exists()


def test_a_line_that_has_not_reached_the_machine_yet_is_marked(board: TestClient, far: Far) -> None:
    store.append_inbox(copy_repo(), "scan", "reply", "Go on.", keys=board_keys())

    waiting = board.get(f"/loop/{COPY}/scan?tab=inbox").text
    turn("far", far.ask)
    arrived = board.get(f"/loop/{COPY}/scan?tab=inbox").text

    assert "not delivered to far yet" in waiting and "Go on." in waiting
    assert "not delivered to far yet" not in arrived and "Go on." in arrived


def test_an_answer_from_the_board_is_written_into_the_copy(board: TestClient, far: Far) -> None:
    token = board.app.state.token  # type: ignore[attr-defined]

    sent = board.post(f"/loop/{COPY}/scan/reply", data={"token": token, "text": "Use the second source."})

    assert sent.status_code == 303
    (entry,) = store.read_inbox(copy_repo(), "scan")[0]
    assert entry.text == "Use the second source."


# ---- start and end from the page ----


def start_form(board: TestClient, **fields: str) -> dict[str, str]:
    token = board.app.state.token  # type: ignore[attr-defined]
    return {"token": token, "command": "touch started-here", "files": "", "again": "yes", **fields}


@pytest.fixture
def startable(far: Far, tmp_path: Path) -> TestClient:
    declare_start(far, "touch started-here")
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    return let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=True))


def test_start_with_the_tick_is_sent_to_the_machine_and_the_tick_is_remembered(startable: TestClient) -> None:
    page = startable.post(f"/loop/{COPY}/scan/start", data=start_form(startable, confirm="yes")).text

    (request,) = requests_of("far").glob("*.json")
    asked = json.loads(request.read_text(encoding="utf-8"))
    assert (asked["do"], asked["key"], asked["loop"], asked["command"]) == (
        "start",
        "some-repo",
        "scan",
        "touch started-here",
    )
    assert "Start sent to far" in page and "Start is on its way to far" in page
    assert "I have read the command" not in startable.get(f"/loop/{COPY}/scan").text


def test_start_without_the_tick_sends_nothing(startable: TestClient) -> None:
    page = startable.post(f"/loop/{COPY}/scan/start", data=start_form(startable)).text

    assert "first start of this command" in page and not list(requests_of("far").glob("*.json"))


def test_a_second_start_while_one_is_on_its_way_sends_nothing_more(startable: TestClient) -> None:
    startable.post(f"/loop/{COPY}/scan/start", data=start_form(startable, confirm="yes"))

    page = startable.post(f"/loop/{COPY}/scan/start", data=start_form(startable)).text

    assert "already on its way" in page and len(list(requests_of("far").glob("*.json"))) == 1


def test_the_page_says_where_the_command_runs_and_what_the_machine_last_said(
    startable: TestClient, far: Far
) -> None:
    before = startable.get(f"/loop/{COPY}/scan").text
    startable.post(f"/loop/{COPY}/scan/start", data=start_form(startable, confirm="yes"))
    declare_start(far, "touch changed-there")  # after the person read the command and pressed Start

    turn("far", far.ask)
    page = startable.get(f"/loop/{COPY}/scan").text

    assert "It runs on far" in before and "It runs here" not in before
    assert "far did not start it" in page and "changed" in page
    assert not (far_repo(far) / "started-here").exists() and not (far_repo(far) / "changed-there").exists()


def test_end_is_sent_only_for_a_process_the_machine_reports_alive(startable: TestClient) -> None:
    token = startable.app.state.token  # type: ignore[attr-defined]

    nothing = startable.post(f"/loop/{COPY}/scan/kill", data={"token": token}).text
    process = {"pid": 4242, "command": "run", "started": now().isoformat(), "alive": True, "confirmed": True}
    rewrite_heard({"loops": {"some-repo/scan": {"path": "/srv/some-repo", "process": process}}})
    sent = startable.post(f"/loop/{COPY}/scan/kill", data={"token": token}).text

    assert "nothing" in nothing.lower() and "End sent to far" in sent
    (request,) = requests_of("far").glob("*.json")
    assert json.loads(request.read_text(encoding="utf-8"))["do"] == "end"


def test_a_file_a_loop_on_another_machine_names_opens_on_the_board(far: Far, tmp_path: Path) -> None:
    (far_repo(far) / "plan.md").write_text("# The plan of the far loop\n", encoding="utf-8")
    name_files(far_repo(far), "plan.md")
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}"))

    page = client.get(f"/loop/{COPY}/scan/file", params={"path": "plan.md"})

    assert page.status_code == 200 and "The plan of the far loop" in page.text


@pytest.mark.parametrize("pid", [float("inf"), 1e999, -5, True, "12", None, 2**40])
def test_a_process_report_that_is_no_process_reads_as_none(far: Far, tmp_path: Path, pid: object) -> None:
    turn("far", far.ask)
    (repo,) = find_repos(load_config())
    process = {"pid": pid, "command": "run", "started": now().isoformat(), "alive": True, "confirmed": True}
    path = folder_of("far") / "machine.json"
    kept = json.loads(path.read_text(encoding="utf-8"))
    kept["loops"] = {"some-repo/scan": {"process": process}}
    path.write_text(json.dumps(kept), encoding="utf-8")

    assert Runner(tmp_path / "near-state").process(repo, "scan") is None


def test_the_same_loop_id_on_two_machines_is_no_warning(far: Far, near: Path, tmp_path: Path) -> None:
    near.write_text("machines:\n  - far\n  - other\n", encoding="utf-8")
    turn("far", far.ask)
    turn("other", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=True))

    assert "the same id" not in client.get("/").text
    assert "also has a loop with this id" not in client.get(f"/loop/{COPY}/scan").text


def test_the_page_says_when_the_machine_could_not_read_the_loop(far: Far, tmp_path: Path) -> None:
    turn("far", far.ask)
    (far_repo(far) / ".loops" / "scan" / "loop.json").write_text("{ not json", encoding="utf-8")
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=True))

    page = client.get(f"/loop/{COPY}/scan").text

    assert "could not read this loop at the last sync" in page and "Invalid JSON" in page


def test_the_page_shows_what_a_command_started_on_the_machine_printed(far: Far, tmp_path: Path) -> None:
    declare_start(far, "echo the-tool-was-not-found")
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=True))
    form = start_form(client, confirm="yes", command="echo the-tool-was-not-found")
    client.post(f"/loop/{COPY}/scan/start", data=form)
    turn("far", far.ask)

    page = ""
    for _ in range(50):
        turn("far", far.ask)
        page = client.get(f"/loop/{COPY}/scan").text
        if "the-tool-was-not-found</pre>" in page:
            break
        time.sleep(0.1)

    assert "the-tool-was-not-found</pre>" in page


# ---- what a second look found ----


def last_said(ago: timedelta, ok: bool = False) -> dict[str, object]:
    last = {"do": "start", "ok": ok, "text": "the command changed", "at": (now() - ago).isoformat()}
    return {"loops": {"some-repo/scan": {"path": "/srv/some-repo", "last": last}}}


def test_what_a_machine_said_to_a_start_goes_once_the_loop_wrote_on(board: TestClient, far: Far) -> None:
    rewrite_heard(last_said(timedelta(0)))
    fresh = board.get(f"/loop/{COPY}/scan").text
    rewrite_heard(last_said(timedelta(hours=1)))  # the copy's log holds later lines
    later = board.get(f"/loop/{COPY}/scan").text

    assert "far did not start it" in fresh and "far did not start it" not in later


def test_what_a_machine_said_to_a_start_goes_after_a_day(board: TestClient) -> None:
    rewrite_heard(last_said(timedelta(days=2), ok=True))

    assert "the command changed" not in board.get(f"/loop/{COPY}/scan").text


def test_a_loop_of_a_machine_not_heard_from_is_not_news(far: Far, tmp_path: Path) -> None:
    turn("far", far.ask)
    runner = Runner(tmp_path / "near-state")
    heard = [view.repo.machine for view in views_to_tell(load_config(), runner)]
    rewrite_heard({"heard": (now() - timedelta(minutes=10)).isoformat()})

    assert heard == ["far"]
    assert views_to_tell(load_config(), runner) == []
    assert [view.repo.machine for view in views_as_shown(load_config(), runner)] == ["far"]


def test_the_boards_name_says_machines_once_one_is_named(board: TestClient, near: Path) -> None:
    with_one = board.get("/").text
    near.write_text("machines: []\n", encoding="utf-8")
    without = board.get("/").text

    assert "the agent loops on your machines" in with_one
    assert "the agent loops on this machine" in without and "your machines" not in without


def test_a_paused_loop_whose_process_ended_says_so(
    far: Far, tmp_path: Path, helper: types.ModuleType
) -> None:
    with far.there():
        store.append_inbox(far_repo(far), "scan", "pause", keys=board_keys())
        helper.inbox("scan", far_repo(far))
    turn("far", far.ask)
    app = create_app(runner=Runner(tmp_path / "near-state"), allowed_hosts=frozenset({HOST}))
    client = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=True))
    process = {"pid": 4242, "command": "run", "started": now().isoformat(), "alive": True, "confirmed": True}
    known = {"path": "/srv/some-repo", "held": [], "untrusted": []}

    rewrite_heard({"loops": {"some-repo/scan": {**known, "process": process}}})
    alive = client.get(f"/loop/{COPY}/scan").text
    rewrite_heard({"loops": {"some-repo/scan": {**known, "process": {**process, "alive": False}}}})
    ended = client.get(f"/loop/{COPY}/scan").text

    assert "took your pause" in alive and "Its process has ended" not in alive
    assert "took your pause" in ended and "Its process has ended" in ended
