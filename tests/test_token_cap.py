"""A cap in tokens, and what a loop spent in tokens on the first page, the loop's page and `status`."""

from __future__ import annotations

import json
import types
from datetime import timedelta
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient

from loopcaptain.board.app import create_app
from loopcaptain.board.discover import Config
from loopcaptain.board.filters import tokens
from loopcaptain.board.steer import Runner
from loopcaptain.board.trend import caps_of
from loopcaptain.cli import main as cli_main
from loopcaptain.mcp_server import server as mcp
from loopcaptain.protocol import spec_text, store
from loopcaptain.protocol.models import Manifest, StopReason
from loopcaptain.protocol.state import STATUS_TEXT, fold
from loopcaptain.protocol.validate import validate_loop, validate_repo
from tests.conftest import STEPS
from tests.test_board import HOST, let_in
from tests.test_protocol import NOW, state_of

LATER = NOW + timedelta(days=3650)


@pytest.fixture
def client(scan: Path, tmp_path: Path) -> TestClient:
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "state"),
        allowed_hosts=frozenset({HOST}),
    )
    return let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))


def subscription_loop(repo: Path, helper: types.ModuleType, **manifest: object) -> None:
    """A loop that reports tokens and no dollars: one finished round of 1,250,000 tokens."""
    helper.register("plan", {"title": "On a plan", **manifest}, repo)
    helper.emit("plan", "round_started", {"round": 1}, repo)
    cost = {"tokens_in": 200_000, "tokens_out": 50_000, "tokens_cache_read": 1_000_000}
    helper.emit("plan", "round_finished", {"round": 1, "verdict": "continue", "cost": cost}, repo)


@pytest.mark.parametrize(("cap", "status"), [(110, "capped"), (111, "idle")])
def test_a_token_cap_marks_an_idle_loop_that_reached_it_as_capped(
    scan: Path, helper: types.ModuleType, cap: int, status: str
) -> None:
    """Round 1 of the fixture spent 100 tokens in and 10 out."""
    helper.register("scan", {"title": "Market scan", "token_cap": cap}, scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    assert state_of(scan, LATER).status == status
    assert validate_repo(scan) == []


def test_cache_tokens_count_against_the_cap_as_they_count_in_the_sum(
    repo: Path, helper: types.ModuleType
) -> None:
    subscription_loop(repo, helper, token_cap=1_250_000)
    manifest = store.read_manifest(repo, "plan")
    events, _ = store.read_events(repo, "plan")

    state = fold(manifest, events, [], LATER)

    assert state.tokens == 1_250_000 and state.status == "capped"


@pytest.mark.parametrize("written", ["2000000.0", "2e6", "2E+6"])
def test_a_token_cap_written_as_a_whole_number_with_a_point_or_an_exponent_is_a_cap(
    repo: Path, helper: types.ModuleType, written: str
) -> None:
    """The published schema takes such a number as an integer; read as no cap, the loop ran uncapped."""
    helper.register("plan", {"title": "On a plan"}, repo)
    path = repo / ".loops" / "plan" / "loop.json"
    path.write_text(path.read_text(encoding="utf-8").replace("{", '{"token_cap": ' + written + ",", 1))

    cap = store.read_manifest(repo, "plan").token_cap

    assert cap == 2_000_000 and isinstance(cap, int)
    assert validate_loop(repo, "plan").warnings == []


@pytest.mark.parametrize("written", ["200k", 0, -5, 1.5, 0.0, float("inf"), float("nan"), True, [1], "5"])
def test_a_token_cap_that_is_no_whole_number_above_zero_reads_as_none_with_a_warning(
    repo: Path, helper: types.ModuleType, written: object
) -> None:
    """The name was any loop's to use before the standard took it: such a `loop.json` stays readable."""
    helper.register("plan", {"title": "On a plan", "token_cap": written}, repo)

    report = validate_loop(repo, "plan")

    assert store.read_manifest(repo, "plan").token_cap is None
    assert report.problems == []
    assert report.warnings == [
        "loop.json: token_cap is not a whole number of at least 1; the board shows no token cap"
    ]


def test_a_loop_without_a_token_cap_reads_as_before_and_a_whole_number_is_kept() -> None:
    assert Manifest.model_validate({"id": "x"}).token_cap is None
    assert Manifest.model_validate({"id": "x", "token_cap": 5}).token_cap == 5


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("round_finished", {"round": 2, "verdict": "stopped", "stop_reason": "cost_cap"}),
        ("loop_stopped", {"stop_reason": "cost_cap"}),
    ],
)
def test_a_loop_that_says_it_stopped_at_its_token_cap_is_capped(
    scan: Path, helper: types.ModuleType, event: str, fields: dict[str, object]
) -> None:
    if event == "loop_stopped":
        helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    helper.emit("scan", event, fields, scan)

    assert state_of(scan, LATER).status == "capped"
    assert "tokens" in STATUS_TEXT["capped"]


def test_a_stop_at_the_token_cap_takes_no_reason_an_earlier_board_would_refuse() -> None:
    """A reader refuses a whole line whose `stop_reason` it does not know: the list does not grow."""
    text = " ".join(spec_text().split())

    assert set(get_args(StopReason)) == {
        "goal_met",
        "round_cap",
        "cost_cap",
        "runtime_cap",
        "person",
        "no_progress",
        "error",
        "impossible",
    }
    assert "stops at its `token_cap` says `cost_cap`" in text


@pytest.mark.parametrize(
    ("count", "shown"),
    [(0, ""), (110, "110"), (1_499, "1k"), (48_600, "49k"), (999_600, "1.0M"), (1_250_000, "1.2M")],
)
def test_a_token_count_reads_short(count: int, shown: str) -> None:
    assert tokens(count) == shown


def test_the_cap_bars_hold_tokens_against_the_token_cap(repo: Path, helper: types.ModuleType) -> None:
    subscription_loop(repo, helper, token_cap=5_000_000)
    manifest = store.read_manifest(repo, "plan")
    events, _ = store.read_events(repo, "plan")

    bar = next(bar for bar in caps_of(fold(manifest, events, [], LATER)) if bar.name == "tokens")

    assert (bar.used, bar.cap, bar.share) == ("1.2M", "5.0M", 0.25)


def test_the_first_page_shows_tokens_for_a_loop_that_reports_no_dollars(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    subscription_loop(scan, helper)

    page = client.get("/").text
    row = page[page.index("On a plan") :].split("</tr>", 1)[0]

    assert '<span class="tok">1.2M tokens</span>' in row
    assert '<span class="tok">110 tokens</span>' in page  # the loop with dollars shows its tokens too


def test_the_first_page_shows_tokens_against_the_cap_and_marks_the_loop_capped(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    subscription_loop(scan, helper, token_cap=1_000_000)

    page = client.get("/").text
    row = (
        page[: page.index("On a plan")].rsplit("<tr", 1)[1]
        + page[page.index("On a plan") :].split("</tr>")[0]
    )

    assert '<span class="tok">1.2M / 1.0M tokens</span>' in row
    assert 'class="pill capped"' in row


def test_the_loop_page_shows_tokens_against_the_cap_with_a_bar(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    subscription_loop(scan, helper, token_cap=5_000_000)

    page = client.get("/loop/some-repo/plan").text

    assert "<b>1.2M</b><span>tokens, cap 5.0M</span>" in page
    assert 'aria-label="tokens: 1.2M of 5.0M"' in page


def test_the_loop_page_shows_tokens_without_a_cap_and_no_token_figure_where_none_is_reported(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.register("quiet", {"title": "Quiet", "steps": STEPS}, scan)

    assert "<b>110</b><span>tokens</span>" in client.get("/loop/some-repo/scan").text
    assert "<span>tokens" not in client.get("/loop/some-repo/quiet").text


def test_status_carries_the_tokens_in_its_lines_and_its_json_rows(
    scan: Path,
    helper: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    subscription_loop(scan, helper)
    helper.register("quiet", {"title": "Quiet"}, scan)
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["status", "--all"]) == 0
    lines = {line.split()[1]: line for line in capsys.readouterr().out.splitlines()[:-1]}
    assert cli_main(["status", "--json", "--all"]) == 0
    rows = {row["loop"]: row for row in map(json.loads, capsys.readouterr().out.splitlines())}

    assert "  1.2M tokens  " in lines["some-repo/plan"] and "tokens" not in lines["some-repo/quiet"]
    assert (rows["plan"]["tokens"], rows["scan"]["tokens"], rows["quiet"]["tokens"]) == (1_250_000, 110, 0)


def test_the_status_tool_names_the_tokens_and_the_cap(
    repo: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    subscription_loop(repo, helper, token_cap=5_000_000)

    status = mcp.loop_status("plan", repo=str(repo))

    assert (status["tokens"], status["token_cap"]) == (1_250_000, 5_000_000)
    assert "token_cap" in (mcp.loop_register.__doc__ or "")


def test_the_standard_names_the_token_cap_and_how_tokens_count() -> None:
    text = " ".join(spec_text().split())

    assert "`token_cap`" in text and "`tokens_in`, `tokens_out`, `tokens_cache_read` and" in text


def test_a_token_cap_no_sum_can_reach_counts_as_none_and_the_pages_still_open(
    client: TestClient, scan: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole number of any size is read; dividing by one a float cannot hold broke every page."""
    monkeypatch.chdir(scan)
    subscription_loop(scan, helper, token_cap=10**400)

    state = fold(store.read_manifest(scan, "plan"), store.read_events(scan, "plan")[0], [], LATER)
    first, page = client.get("/"), client.get("/loop/some-repo/plan")

    assert state.manifest.token_cap is None and state.status == "idle" and caps_of(state) == []
    assert first.status_code == 200 and '<span class="tok">1.2M tokens</span>' in first.text
    assert page.status_code == 200 and "<b>1.2M</b><span>tokens</span>" in page.text
    assert mcp.loop_status("plan", repo=str(scan))["token_cap"] is None
    report = validate_loop(scan, "plan")
    assert report.problems == []
    assert any("token_cap is larger than any count" in line for line in report.warnings)
