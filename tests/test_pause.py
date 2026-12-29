"""Pause and resume: two kinds of inbox line, the paused status folded from them, the board's two
buttons, and the example loop that stands still and goes on."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loopcaptain.board.app import create_app
from loopcaptain.board.discover import Config, LoopView, load_all
from loopcaptain.board.overview import group_of, needs_look
from loopcaptain.board.steer import Runner
from loopcaptain.cli import main as cli_main
from loopcaptain.cli import write_schemas
from loopcaptain.demo import SEEDED_ROUNDS, write_demo
from loopcaptain.mcp_server import server as mcp
from loopcaptain.protocol import signing, spec_text, store
from loopcaptain.protocol.state import STALE_AFTER, LoopState, fold
from loopcaptain.protocol.validate import validate_repo
from tests.test_board import HOST, let_in, token_of
from tests.test_demo import LOOP
from tests.test_demo import state_of as demo_state
from tests.test_protocol import NOW, state_of

YEARS_ON = NOW + timedelta(days=3650)
PAGE = "/loop/some-repo/scan"


@pytest.fixture
def client(scan: Path, tmp_path: Path) -> TestClient:
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "state"),
        allowed_hosts=frozenset({HOST}),
    )
    return let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))


def send(repo: Path, kind: str) -> str:
    """One line as the board writes it, signed for the loop."""
    return store.append_inbox(repo, "scan", kind, keys=signing.board_keys()).id  # type: ignore[arg-type]


def view_of(repo: Path) -> LoopView:
    return next(view for view in load_all(Config(repos=(repo,))) if view.loop_id == "scan")


def fold_at(repo: Path, at: datetime, lines: int) -> LoopState:
    """The state at `at` from the first `lines` event lines: what the board read before the rest."""
    events, _ = store.read_events(repo, "scan")
    inbox, _ = store.read_inbox(repo, "scan")
    return fold(store.read_manifest(repo, "scan"), events[:lines], inbox, at)


def kinds_in(repo: Path) -> list[str]:
    return [entry.kind for entry in store.read_inbox(repo, "scan")[0]]


# ---- the fold ----


def test_a_pause_that_was_sent_and_not_taken_leaves_the_status_and_reads_as_waiting_to_be_taken(
    scan: Path,
) -> None:
    send(scan, "pause")

    state = state_of(scan)

    assert state.status == "running" and state.pause_requested and not state.resume_requested


def test_a_loop_that_took_a_pause_is_paused_while_it_shows_life(scan: Path, helper: types.ModuleType) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    taken = state_of(scan)
    assert taken.last_event is not None

    assert taken.status == "paused" and not taken.pause_requested
    assert state_of(scan, taken.last_event + STALE_AFTER).status == "paused"
    assert state_of(scan, YEARS_ON, process_alive=True).status == "paused"


def test_a_paused_loop_that_went_silent_reads_as_it_would_without_the_pause(
    scan: Path, helper: types.ModuleType
) -> None:
    """The board cannot tell a loop that stands still from one that is gone but by its lines."""
    send(scan, "pause")
    helper.inbox("scan", scan)
    in_a_round = state_of(scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    between_rounds = state_of(scan)
    assert in_a_round.last_event is not None and between_rounds.last_event is not None
    past = timedelta(minutes=1) + STALE_AFTER

    assert state_of(scan, between_rounds.last_event + past).status == "idle"
    assert between_rounds.status == "paused"
    assert fold_at(scan, in_a_round.last_event + past, lines=-1).status == "stalled"


def test_a_pause_taken_in_the_last_read_before_a_loop_ends_does_not_hold_it_for_good(
    scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    send(scan, "pause")
    helper.inbox("scan", scan)  # the last read; the process ends and says nothing more
    last = state_of(scan).last_event
    assert last is not None
    send(scan, "resume")

    left = state_of(scan, last + STALE_AFTER + timedelta(minutes=1))

    assert left.status == "idle" and not left.pause_requested
    helper.emit("scan", "loop_stopped", {"stop_reason": "round_cap"}, scan)
    assert state_of(scan).status == "capped"  # a loop that says it ended is never paused


def test_a_heartbeat_keeps_a_paused_loop_paused_for_as_long_as_it_promises(
    scan: Path, helper: types.ModuleType
) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    last = state_of(scan).last_event
    assert last is not None
    back = (last + timedelta(days=2)).isoformat()
    helper.emit("scan", "heartbeat", {"text": "Paused.", "next_at": back}, scan)

    assert state_of(scan, last + timedelta(days=2)).status == "paused"
    assert state_of(scan, last + timedelta(days=3)).status == "stalled"


def test_a_resume_that_was_sent_keeps_the_loop_paused_until_the_loop_takes_it(
    scan: Path, helper: types.ModuleType
) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    send(scan, "resume")
    waiting = state_of(scan)
    helper.inbox("scan", scan)
    taken = state_of(scan)

    assert waiting.status == "paused" and waiting.resume_requested
    assert taken.status == "running" and not taken.resume_requested and not taken.pause_requested
    assert state_of(scan, YEARS_ON).status == "stalled"  # silence counts again


def test_a_pause_and_a_resume_taken_together_leave_the_loop_as_it_was(
    scan: Path, helper: types.ModuleType
) -> None:
    send(scan, "pause")
    send(scan, "resume")
    asked = state_of(scan)
    helper.inbox("scan", scan)

    assert not asked.pause_requested  # the person's last word decides
    assert state_of(scan).status == "running"


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("round_started", {"round": 3}),
        ("step_started", {"round": 2, "step": "research"}),
        ("loop_started", {}),
    ],
)
def test_a_loop_that_goes_on_working_after_a_pause_it_took_is_not_paused(
    scan: Path, helper: types.ModuleType, event: str, fields: dict[str, object]
) -> None:
    """A loop written before the two kinds takes every line and acts on those it knows."""
    send(scan, "pause")
    helper.inbox("scan", scan)
    helper.emit("scan", event, fields, scan)

    assert state_of(scan).status == "running"


def test_a_paused_loop_may_finish_its_step_and_say_it_is_alive(scan: Path, helper: types.ModuleType) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    helper.emit("scan", "step_finished", {"round": 2, "step": "plan"}, scan)
    helper.emit("scan", "heartbeat", {"text": "Paused."}, scan)

    assert state_of(scan).status == "paused"
    assert validate_repo(scan) == []


def test_a_pause_changes_nothing_for_a_loop_that_is_done(scan: Path, helper: types.ModuleType) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)

    assert state_of(scan).status == "done"


def test_a_stop_ends_a_paused_loop(scan: Path, helper: types.ModuleType) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    send(scan, "stop")
    helper.inbox("scan", scan)
    helper.emit("scan", "loop_stopped", {"stop_reason": "person"}, scan)

    assert state_of(scan).status == "stopped"


def test_a_pause_the_board_did_not_sign_pauses_nothing(scan: Path, helper: types.ModuleType) -> None:
    signing.board_keys()  # a board has run here, so a forged line can be told apart
    forged = '{"id": "f1", "ts": "2026-11-15T00:00:00Z", "kind": "pause", "loop": "scan"}'
    store.append_line(scan / ".loops" / "scan" / "inbox.jsonl", forged)
    before = view_of(scan).state
    helper.inbox("scan", scan)
    after = view_of(scan).state

    assert before is not None and not before.pause_requested
    assert after is not None and after.status == "running"


def test_a_paused_loop_is_not_one_that_needs_a_look(scan: Path, helper: types.ModuleType) -> None:
    send(scan, "pause")
    helper.inbox("scan", scan)

    view = view_of(scan)

    assert view.state is not None and view.state.status == "paused"
    assert not needs_look(view) and group_of(view) == "idle"


def test_a_blocking_questions_timeout_stands_still_while_the_loop_is_paused(scan: Path) -> None:
    """The loop stops counting its wait while it is held; the board dropped the question meanwhile."""
    asked = state_of(scan).last_event + timedelta(hours=1)

    def write(after: timedelta, line: dict[str, object]) -> None:
        with (store.loop_dir(scan, "scan") / "events.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"ts": (asked + after).isoformat(), **line}) + "\n")

    ask = {"event": "question", "round": 2, "text": "Which?", "blocks": True, "timeout_s": 60}
    write(timedelta(0), ask)
    write(timedelta(seconds=10), {"event": "inbox_read", "ids": [send(scan, "pause")]})
    half_an_hour = timedelta(minutes=30)

    held = state_of(scan, asked + half_an_hour)
    silent = state_of(scan, asked + half_an_hour + STALE_AFTER)

    assert held.status == "paused" and held.question is not None and held.question.gives_up is None
    assert silent.question is None  # gone silent, it reads as it would without the pause

    write(half_an_hour, {"event": "inbox_read", "ids": [send(scan, "resume")]})
    over = asked + half_an_hour + timedelta(seconds=50)  # ten seconds ran before the pause
    going = state_of(scan, over - timedelta(seconds=5))

    assert going.status == "waiting" and going.question is not None and going.question.gives_up == over
    assert state_of(scan, over + timedelta(seconds=5)).question is None


# ---- the standard ----


def test_the_standard_its_schema_and_the_tools_name_both_kinds(tmp_path: Path) -> None:
    text = " ".join(spec_text().split())
    schema = json.loads(next(p for p in write_schemas(tmp_path) if p.name == "inbox.schema.json").read_text())

    assert "`pause`:" in text and "`resume`:" in text
    assert schema["properties"]["kind"]["enum"] == ["reply", "stop", "pause", "resume"]
    assert 'kind "pause"' in (mcp.inbox_read.__doc__ or "") and 'kind "resume"' in (
        mcp.inbox_read.__doc__ or ""
    )


def test_the_inbox_command_and_the_inbox_tool_hand_both_kinds_to_the_loop(
    scan: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOPCAPTAIN_MCP_ROOTS", str(scan))
    send(scan, "pause")
    assert cli_main(["inbox", "scan", "--repo", str(scan)]) == 0
    send(scan, "resume")

    taken = mcp.inbox_read("scan", repo=str(scan))

    assert capsys.readouterr().out == "pause\t\n"
    assert [(entry["kind"], entry["signed"]) for entry in taken] == [("resume", True)]
    assert mcp.loop_status("scan", repo=str(scan))["pause_requested"] is False


def test_the_lines_the_standard_prints_for_a_pause_wait_and_hand_on_what_they_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pasted as printed, the lines run with the one name the loop above them imports, `board`."""
    before, after = spec_text().split("def paused(messages, every_s=30):", 1)
    source = (
        before.rsplit("```python\n", 1)[1] + "def paused(messages, every_s=30):" + after.split("```", 1)[0]
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)
    later = [[{"kind": "reply", "signed": True}], [], [{"kind": "resume", "signed": True}]]
    said: list[str] = []
    names: dict[str, object] = {
        "board": types.SimpleNamespace(
            inbox=lambda _: later.pop(0), emit=lambda _loop, event, _fields: said.append(event)
        ),
    }
    exec(source, names)
    paused = names["paused"]

    assert [m["kind"] for m in paused([{"kind": "pause", "signed": True}])] == ["pause", "reply", "resume"]  # type: ignore[operator]
    assert later == [] and said == ["heartbeat"]  # alive at once; the next one twenty looks on
    later.extend([[] for _ in range(20)] + [[{"kind": "resume", "signed": True}]])
    paused([{"kind": "pause", "signed": True}])  # type: ignore[operator]
    assert said == ["heartbeat"] * 3
    later.append([{"kind": "stop", "signed": True}])
    assert [m["kind"] for m in paused([{"kind": "pause", "signed": True}])] == ["pause", "stop"]  # type: ignore[operator]
    assert paused([{"kind": "pause", "signed": None}]) == [{"kind": "pause", "signed": None}]  # type: ignore[operator]


def test_the_standard_says_how_long_a_pause_holds_and_that_a_loop_that_ends_says_so() -> None:
    text = " ".join(spec_text().split())

    assert "Silent for longer, it reads as it would without the pause" in text
    assert "holds nothing: the loop ends, and says so with `loop_stopped`" in text
    assert "A loop that is started again is not paused: a start is a fresh run" in text
    assert '[-1:] == ["pause"]: board.emit("market-scan", "loop_stopped"' in text


# ---- the board ----


def test_pause_is_written_once_signed_and_the_page_says_it_waits_to_be_taken(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    before = client.get(PAGE).text
    sent = [client.post(f"{PAGE}/pause", data={"token": token_of(client)}) for _ in range(2)]
    page = client.get(PAGE).text

    assert ">Pause</button>" in before and ">Resume</button>" not in before
    assert "note=Pause%20sent" in sent[0].headers["location"]
    assert "already%20waiting" in sent[1].headers["location"]
    assert kinds_in(scan) == ["pause"]
    assert [entry["signed"] for entry in helper.inbox("scan", scan)] == [True]
    assert "A Pause is waiting for the loop to take it" in page and ">Pause</button>" not in page
    assert ">Resume</button>" in page and 'class="pill running"' in page


def test_a_paused_loop_shows_as_paused_and_offers_resume_and_stop(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    client.post(f"{PAGE}/pause", data={"token": token_of(client)})
    helper.inbox("scan", scan)

    page = client.get(PAGE).text
    first = client.get("/").text
    again = client.post(f"{PAGE}/pause", data={"token": token_of(client)})

    assert '<span class="pill paused">paused</span>' in page and ">Resume</button>" in page
    assert ">Pause</button>" not in page and "Stop before the next round" in page
    assert 'class="pill paused"' in first and "<b>0</b><span>need a look</span>" in first
    assert "already%20paused" in again.headers["location"] and kinds_in(scan) == ["pause"]


def test_resume_is_written_once_and_the_page_says_it_waits_to_be_taken(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    client.post(f"{PAGE}/pause", data={"token": token_of(client)})
    helper.inbox("scan", scan)

    sent = [client.post(f"{PAGE}/resume", data={"token": token_of(client)}) for _ in range(2)]
    page = client.get(PAGE).text
    helper.inbox("scan", scan)
    after = client.get(PAGE).text

    assert "note=Resume%20sent" in sent[0].headers["location"]
    assert "already%20waiting" in sent[1].headers["location"]
    assert kinds_in(scan) == ["pause", "resume"]
    assert "Resume is waiting for the loop" in page and 'class="pill paused"' in page
    assert 'class="pill running"' in after and ">Pause</button>" in after and ">Resume</button>" not in after


def test_stop_and_resume_say_that_an_idle_agent_session_waits_for_a_message(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """Both said the loop reads its inbox and acts; a session at its prompt reads nothing until written to."""
    client.post(f"{PAGE}/pause", data={"token": token_of(client)})
    helper.inbox("scan", scan)

    resumed = client.get(client.post(f"{PAGE}/resume", data={"token": token_of(client)}).headers["location"])
    stopped = client.get(client.post(f"{PAGE}/stop", data={"token": token_of(client)}).headers["location"])

    waits = "An agent session that sits idle does nothing until you write to it in the agent"
    assert f"Resume sent. The loop goes on when it next reads its inbox. {waits}." in resumed.text
    assert f"Stop sent. The loop reads it where it stands still and ends. {waits}" in stopped.text


def test_a_resume_takes_back_a_pause_the_loop_has_not_taken(client: TestClient, scan: Path) -> None:
    client.post(f"{PAGE}/pause", data={"token": token_of(client)})

    sent = client.post(f"{PAGE}/resume", data={"token": token_of(client)})
    page = client.get(PAGE).text

    assert "note=Resume%20sent" in sent.headers["location"] and kinds_in(scan) == ["pause", "resume"]
    assert "A Pause is waiting" not in page and ">Pause</button>" in page


def test_a_resume_for_a_loop_that_is_not_paused_is_not_sent(client: TestClient, scan: Path) -> None:
    sent = client.post(f"{PAGE}/resume", data={"token": token_of(client)})

    assert "error=No%20resume%20was%20sent" in sent.headers["location"]
    assert kinds_in(scan) == []


def test_a_pause_for_a_loop_that_starts_no_further_round_is_not_sent(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)

    sent = client.post(f"{PAGE}/pause", data={"token": token_of(client)})

    assert "error=No%20pause%20was%20sent" in sent.headers["location"] and kinds_in(scan) == []
    assert ">Pause</button>" not in client.get(PAGE).text


def test_a_pause_is_offered_for_an_idle_loop_whose_last_line_is_fresh(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """An agent session its Stop hook reports is idle while a turn runs: its lines come when a turn ends."""
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    page = client.get(PAGE).text
    sent = client.post(f"{PAGE}/pause", data={"token": token_of(client)})

    assert 'class="pill idle"' in page and ">Pause</button>" in page
    assert "note=Pause%20sent" in sent.headers["location"] and kinds_in(scan) == ["pause"]


def test_a_pause_is_not_offered_and_not_sent_for_an_idle_loop_nothing_would_read_it_for(
    client: TestClient, scan: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between rounds and silent, with no process alive, a pause would wait unread and hold the next start."""
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    later = datetime.now(UTC) + STALE_AFTER + timedelta(minutes=1)
    monkeypatch.setattr("loopcaptain.board.discover.now", lambda: later)

    page = client.get(PAGE).text
    sent = client.post(f"{PAGE}/pause", data={"token": token_of(client)})

    assert 'class="pill idle"' in page and ">Pause</button>" not in page
    assert "Stop before the next round" in page  # a stop is still taken at the next start
    assert "error=No%20pause%20was%20sent" in sent.headers["location"] and kinds_in(scan) == []


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_pause_and_resume_need_this_servers_token_and_the_cookie(
    client: TestClient, scan: Path, action: str
) -> None:
    wrong = client.post(f"{PAGE}/{action}", data={"token": "guess"})
    missing = client.post(f"{PAGE}/{action}", data={})
    client.cookies.clear()
    stranger = client.post(f"{PAGE}/{action}", data={"token": token_of(client)})

    assert (wrong.status_code, missing.status_code, stranger.status_code) == (303, 422, 401)
    assert wrong.headers["location"].startswith(f"{PAGE}?error=Nothing%20was%20sent")
    assert kinds_in(scan) == []


def test_the_messages_tab_says_what_a_pause_and_a_resume_are(client: TestClient, scan: Path) -> None:
    client.post(f"{PAGE}/pause", data={"token": token_of(client)})
    client.post(f"{PAGE}/resume", data={"token": token_of(client)})

    page = client.get(f"{PAGE}?tab=inbox").text

    assert "Stand still until Resume." in page and "Go on." in page
    assert "Stop after the current round." not in page


def test_start_asks_before_a_second_copy_of_a_paused_loop(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    manifest = store.read_manifest(scan, "scan").model_dump(exclude={"id", "protocol"}, exclude_none=True)
    helper.register("scan", {**manifest, "commands": {"start": "python3 loop.py"}}, scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    idle = client.get(PAGE).text
    send(scan, "pause")
    helper.inbox("scan", scan)

    assert 'name="again" value="yes"' not in idle
    assert 'name="again" value="yes"' in client.get(PAGE).text


# ---- the example loop ----


def wait_for(repo: Path, status: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while demo_state(repo).status != status:
        assert process.poll() is None, f"the loop ended before it was {status}"
        assert time.monotonic() < deadline, f"the loop was never {status}"
        time.sleep(0.05)


def test_the_example_stands_still_at_a_pause_and_goes_on_at_a_resume(tmp_path: Path) -> None:
    repo = write_demo(tmp_path / "demo")
    keys = signing.board_keys()
    store.append_inbox(repo, LOOP, "pause", keys=keys)
    command = [sys.executable, "loop.py", "--pace", "0.1", "--wait", "0", "--rounds", "1"]

    with subprocess.Popen(command, cwd=repo) as process:
        wait_for(repo, "paused", process)
        time.sleep(0.5)
        held = demo_state(repo)
        store.append_inbox(repo, LOOP, "resume", keys=keys)
        process.wait(timeout=60)
    after = demo_state(repo)

    assert len(held.rounds) == SEEDED_ROUNDS and held.last_line == "heartbeat"
    assert len(after.rounds) == SEEDED_ROUNDS + 1 and after.status != "paused"
    assert all(item.read for item in after.inbox)
    assert validate_repo(repo) == []


def test_a_stop_still_stops_the_example_while_it_is_paused(tmp_path: Path) -> None:
    repo = write_demo(tmp_path / "demo")
    keys = signing.board_keys()
    store.append_inbox(repo, LOOP, "pause", keys=keys)
    command = [sys.executable, "loop.py", "--pace", "0.1", "--wait", "0", "--rounds", "1"]

    with subprocess.Popen(command, cwd=repo) as process:
        wait_for(repo, "paused", process)
        store.append_inbox(repo, LOOP, "stop", keys=keys)
        process.wait(timeout=60)
    state = demo_state(repo)

    assert len(state.rounds) == SEEDED_ROUNDS and state.status == "stopped"
    assert state.ended is not None and state.ended.stop_reason == "person"


def test_the_example_says_it_ended_where_a_pause_came_during_its_last_round(tmp_path: Path) -> None:
    repo = write_demo(tmp_path / "demo")
    keys = signing.board_keys()
    command = [sys.executable, "loop.py", "--pace", "0.2", "--wait", "0", "--rounds", "1"]

    with subprocess.Popen(command, cwd=repo) as process:
        while len(demo_state(repo).rounds) == SEEDED_ROUNDS:
            assert process.poll() is None, "the loop ended before its round began"
            time.sleep(0.05)
        store.append_inbox(repo, LOOP, "pause", keys=keys)
        process.wait(timeout=60)
    state = demo_state(repo)

    assert all(item.read for item in state.inbox) and state.status == "capped"
    assert state.ended is not None and state.ended.stop_reason == "round_cap"
    assert validate_repo(repo) == []


def example_of(repo: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """The example's `loop.py` as a module, in its folder, with a sleep that takes no time."""
    monkeypatch.chdir(repo)
    monkeypatch.syspath_prepend(str(repo))
    spec = importlib.util.spec_from_file_location("example_loop", repo / "loop.py")
    assert spec is not None and spec.loader is not None
    example = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(example)
    finally:
        sys.modules.pop("loops", None)
    monkeypatch.setattr(example.time, "sleep", lambda _: None)
    monkeypatch.setattr(example, "ALIVE_EVERY_S", 0)
    return example


def test_the_example_says_it_is_alive_again_and_again_while_a_pause_lasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = write_demo(tmp_path / "demo")
    example = example_of(repo, monkeypatch)
    later = [[], [], [{"kind": "resume", "signed": True}]]
    monkeypatch.setattr(example.loops, "inbox", lambda _: later.pop(0))

    example.wait_while_paused([{"kind": "pause", "signed": True}], 0)

    events, _ = store.read_events(repo, LOOP)
    assert [event.event for event in events[-3:]] == ["heartbeat"] * 3 and later == []


def test_the_example_says_it_is_alive_while_it_is_paused_with_its_question_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Silent there, it read as paused for 45 minutes and then lost Resume on its page."""
    repo = write_demo(tmp_path / "demo")
    example = example_of(repo, monkeypatch)
    answer = {"kind": "reply", "signed": True, "stale": False, "choice": "leads", "text": ""}
    later = [
        [{"kind": "pause", "signed": True, "stale": False}],
        [],
        [],
        [{"kind": "resume", "signed": True, "stale": False}, answer],
    ]
    monkeypatch.setattr(example.loops, "inbox", lambda _: later.pop(0))

    picked = example.ask_audience(SEEDED_ROUNDS + 1, 0, wait_s=1)

    events, _ = store.read_events(repo, LOOP)
    assert picked == "Team leads" and later == []
    assert [event.event for event in events[-4:]] == ["question", *["heartbeat"] * 3]


def test_the_example_steers_its_round_with_a_note_sent_after_the_answer_during_a_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused on its question, it marked a note that followed the answer read and dropped it."""
    repo = write_demo(tmp_path / "demo")
    example = example_of(repo, monkeypatch)
    answer = {"kind": "reply", "signed": True, "stale": False, "choice": "leads", "text": ""}
    note = {"kind": "reply", "signed": True, "stale": False, "text": "Keep it short."}
    later = [
        [],
        [{"kind": "pause", "signed": True, "stale": False}],
        [answer],
        [note],
        [{"kind": "resume", "signed": True, "stale": False}],
        [],
    ]
    monkeypatch.setattr(example.loops, "inbox", lambda _: later.pop(0))

    assert example.main(["--rounds", "1", "--pace", "0", "--wait", "1"]) == 0

    page = (repo / "out" / "dashboard.md").read_text(encoding="utf-8")
    assert later == [] and f"Round {SEEDED_ROUNDS + 1}. Steered: Keep it short." in page
    assert not (repo / example.KEPT_STEERING).exists()  # used once, by the round it steered
