"""The pages, the forms and the guards of the board, over a temporary repository."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest
from fastapi.testclient import TestClient

from loopcaptain.board import steer, trend
from loopcaptain.board.app import STATUS_ORDER, board_hosts, create_app, named_sessions_for
from loopcaptain.board.discover import (
    Config,
    Repo,
    find_loop,
    find_repos,
    load_all,
    load_config,
    parse_config,
)
from loopcaptain.board.filters import place
from loopcaptain.board.graph import columns, layout
from loopcaptain.board.overview import TOWARD_CHARS
from loopcaptain.board.steer import Runner
from loopcaptain.cli import main as cli_main
from loopcaptain.protocol import signing, store
from loopcaptain.protocol.models import Manifest
from loopcaptain.protocol.state import (
    STALE_AFTER,
    STATUS_TEXT,
    FindingState,
    LoopState,
    RoundState,
    Status,
    StepRun,
    fold,
)
from loopcaptain.protocol.store import StoreError
from tests.conftest import STEPS, name_files

HOST = "board.test"


@pytest.fixture
def client(scan: Path, tmp_path: Path) -> TestClient:
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "state"),
        allowed_hosts=frozenset({HOST}),
    )
    return let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))


def let_in(client: TestClient) -> TestClient:
    """The client as a browser that opened the address `serve` printed."""
    session = client.app.state.session  # type: ignore[attr-defined]
    client.cookies.set(session.cookie_name, session.issue() or "")
    return client


def token_of(client: TestClient) -> str:
    return str(client.app.state.token)  # type: ignore[attr-defined]


def test_overview_lists_the_loop_with_its_status_and_cost(client: TestClient) -> None:
    page = client.get("/")

    assert page.status_code == 200
    assert "Market scan" in page.text and "$0.75" in page.text and 'class="pill running"' in page.text


def test_overview_groups_the_loops_under_the_project_they_live_in(client: TestClient, scan: Path) -> None:
    page = client.get("/").text

    project = page[
        page.index('<tr class="project">') : page.index("</tr>", page.index('<tr class="project">'))
    ]
    assert "Project" in project and "some-repo" in project and "1 loop" in project
    assert str(scan.parent.name) in project  # where the repository is, not only its name
    assert '<span class="id">scan</span>' in page


def test_every_page_carries_the_figures_in_its_header_and_the_overview_head_does_not_repeat_them(
    client: TestClient,
) -> None:
    for path in ("/", "/loop/some-repo/scan", "/connect"):
        header = client.get(path).text.split('<header class="top">', 1)[1].split("</header>", 1)[0]
        assert '<nav class="kpis" aria-label="Totals">' in header, path

    page = client.get("/").text
    head = page.split('<div class="head">', 1)[1].split("</div>", 1)[0]
    assert 'class="kpi' not in head and "waiting for you" not in head and "1 loop in 1 project" in head


def test_a_loop_row_shows_the_branch_it_runs_on_and_keeps_its_id_for_hover(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.register(
        "side", {"title": "Side task", "steps": STEPS, "workspace": {"branch": "loop/side"}}, scan
    )

    page = client.get("/").text

    assert '<span class="id" title="loop side"><code>loop/side</code></span>' in page
    assert '<span class="id">scan</span>' in page  # no branch known: the id stands in


def test_the_repository_line_names_the_folder_once_and_keeps_the_path_for_hover(
    client: TestClient, scan: Path
) -> None:
    page = client.get("/").text
    start = page.index('<summary class="project summary">')
    head = page[start : page.index("</summary>", start)]
    text = re.sub(r"<[^>]+>", " ", head)

    assert text.count("some-repo") == 1
    assert f'title="{place(scan)}"' in head


def test_overview_has_a_tab_for_what_waits_marked_only_when_something_does(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    quiet = client.get("/").text
    assert 'href="http://board.test/?tab=waiting"' in quiet and 'class="kpi hot"' not in quiet

    helper.emit("scan", "question", {"round": 2, "text": "Per seat or per site?"}, scan)
    loops, waiting = client.get("/").text, client.get("/?tab=waiting").text

    assert 'class="kpi hot"' in loops and 'class="waits"' in loops
    assert "Per seat or per site?" not in loops and "<table" in loops
    assert "Per seat or per site?" in waiting and '<section class="ask inline"' in waiting
    assert client.get("/?tab=nonsense").text.count("<table") == 1


def test_a_question_on_the_overview_names_its_project_and_its_loop(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Per seat or per site?"}, scan)

    page = client.get("/?tab=waiting").text

    card = page[
        page.index('<section class="ask inline"') : page.index(
            "</section>", page.index('<section class="ask inline"')
        )
    ]
    assert "<dt>Project</dt><dd>some-repo</dd>" in card
    assert "<dt>Loop</dt>" in card and "Market scan" in card and "round 2" in card


def test_the_overview_pulse_reads_no_loop_and_matches_the_page(
    client: TestClient, scan: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = client.get("/").text
    drawn = re.search(r'data-pulse="([^"]*)"', page)
    assert drawn is not None

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the pulse parsed a loop")

    monkeypatch.setattr("loopcaptain.board.app.load_loop", refuse)
    assert client.get("/pulse").json()["pulse"] == drawn.group(1)
    helper.emit("scan", "check", {"item": "x", "kind": "y", "result": "pass"}, scan)
    assert client.get("/pulse").json()["pulse"] != drawn.group(1)


def test_the_waiting_tab_says_so_when_nothing_waits(client: TestClient) -> None:
    assert "Nothing waits for you" in client.get("/?tab=waiting").text


def test_the_overview_tab_shows_the_graph_and_the_brief_but_no_round_table(client: TestClient) -> None:
    page = client.get("/loop/some-repo/scan")

    assert page.status_code == 200
    assert page.text.count('<g class="node') == 7
    assert 'aria-current="page">Overview' in page.text
    assert "<h2>Round" not in page.text and 'class="grid"' not in page.text


def test_a_link_to_a_round_opens_the_rounds_tab_on_that_round(client: TestClient) -> None:
    page = client.get("/loop/some-repo/scan?round=1")

    assert 'aria-current="page">Rounds' in page.text and 'class="grid"' in page.text
    assert "<h2>Round 1</h2>" in page.text and "abc1234" in page.text
    assert "No source for 40 percent." in page.text and "closed: Fixed." in page.text
    assert '<g class="node' not in page.text


def test_the_findings_tab_lists_what_is_open_now(client: TestClient) -> None:
    page = client.get("/loop/some-repo/scan?tab=findings")

    assert 'aria-current="page">Open findings<span class="n">1</span>' in page.text
    assert "No source for 40 percent." in page.text and "Typo." not in page.text


def test_the_items_tab_shows_checks_and_an_unknown_tab_is_the_overview(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    assert "?tab=items" not in client.get("/loop/some-repo/scan").text
    helper.emit("scan", "check", {"item": "Tool A", "kind": "own trial", "result": "pass"}, scan)

    items = client.get("/loop/some-repo/scan?tab=items")
    unknown = client.get("/loop/some-repo/scan?tab=nonsense")

    assert "Tool A" in items.text and 'class="res pass"' in items.text and 'class="void"' not in items.text
    assert 'aria-current="page">Overview' in unknown.text


def test_a_question_shows_on_both_pages_and_the_answer_lands_in_the_inbox(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Per seat or per site?"}, scan)
    assert "Per seat or per site?" in client.get("/?tab=waiting").text
    assert "Per seat or per site?" in client.get("/loop/some-repo/scan").text

    sent = client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "text": " Per seat. "})

    assert sent.status_code == 303 and "note=Sent" in sent.headers["location"]
    entries, _ = store.read_inbox(scan, "scan")
    assert [(entry.kind, entry.text, entry.round) for entry in entries] == [("reply", "Per seat.", 2)]
    assert "Per seat or per site?" not in client.get("/?tab=waiting").text


def test_stop_is_written_once(client: TestClient, scan: Path) -> None:
    for _ in range(2):
        client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})

    entries, _ = store.read_inbox(scan, "scan")
    assert [entry.kind for entry in entries] == ["stop"]
    assert "Stop is waiting" in client.get("/loop/some-repo/scan").text


@pytest.mark.parametrize("action", ["reply", "stop", "start", "kill"])
def test_a_form_without_this_servers_token_changes_nothing(
    client: TestClient, scan: Path, action: str
) -> None:
    wrong = client.post(f"/loop/some-repo/scan/{action}", data={"token": "guess", "text": "hello"})
    missing = client.post(f"/loop/some-repo/scan/{action}", data={"text": "hello"})

    assert (wrong.status_code, missing.status_code) == (303, 422)
    assert wrong.headers["location"].startswith("/loop/some-repo/scan?error=Nothing%20was%20sent")
    assert store.read_inbox(scan, "scan") == ([], [])
    assert not (scan / "started").exists()


def test_a_request_for_another_host_is_refused(client: TestClient) -> None:
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_an_empty_reply_is_not_sent(client: TestClient, scan: Path) -> None:
    sent = client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "text": "   "})

    assert "error=Nothing" in sent.headers["location"]
    assert store.read_inbox(scan, "scan") == ([], [])


def test_a_message_shows_only_when_this_server_wrote_it(client: TestClient, scan: Path) -> None:
    crafted = client.get("/loop/some-repo/scan?note=Stop%20sent.&error=Your%20key%20leaked&seal=%C3%BC")
    sent = client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})
    followed = client.get(sent.headers["location"])
    tampered = client.get(sent.headers["location"].replace("Stop%20sent", "Nothing%20sent"))

    assert "Stop sent." not in crafted.text and "Your key leaked" not in crafted.text
    assert "Stop sent. The loop ends after its current round." in followed.text
    assert 'class="flash' not in tampered.text


def test_files_render_inside_the_repository_only(client: TestClient, scan: Path) -> None:
    (scan / "notes.md").write_text("# Plan\n\n<script>alert(1)</script>\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    (scan.parent / "outside.md").write_text("secret")
    name_files(scan, "notes.md", "../outside.md", "/etc/passwd", "missing.md")

    inside = client.get("/loop/some-repo/scan/file", params={"path": "notes.md"})

    assert inside.status_code == 200 and "<h1>Plan</h1>" in inside.text and "<table>" in inside.text
    assert "<script>alert" not in inside.text
    for path in ("../outside.md", "/etc/passwd", "missing.md", ""):
        assert client.get("/loop/some-repo/scan/file", params={"path": path}).status_code == 404


def test_pages_send_a_policy_that_forbids_inline_script_and_carry_none(client: TestClient) -> None:
    page = client.get("/loop/some-repo/scan")

    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert not re.search(r"<script(?![^>]*\bsrc=)", page.text)
    assert " style=" not in page.text and " onclick=" not in page.text


def test_unknown_loops_and_repositories_are_404(client: TestClient) -> None:
    assert client.get("/loop/some-repo/ghost").status_code == 404
    assert client.get("/loop/other-repo/scan").status_code == 404


def test_the_pulse_changes_when_the_loop_writes(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    before = client.get("/loop/some-repo/scan/pulse").json()["pulse"]
    helper.emit("scan", "step_finished", {"round": 2, "step": "plan"}, scan)

    assert client.get("/loop/some-repo/scan/pulse").json()["pulse"] != before


def test_connect_page_serves_the_spec_for_copying(client: TestClient) -> None:
    assert "Loops protocol, version 1" in client.get("/connect").text
    assert client.get("/connect/LOOPS.md").text.startswith("# Loops protocol")


def test_connect_page_counts_no_lines_of_the_helper(client: TestClient) -> None:
    """A count printed on the page went stale as the helper grew: it said 60 for about 110 lines."""
    page = client.get("/connect").text.split('<details class="standard">', 1)[0]

    assert "a helper, standard library only" in page and re.search(r"helper of \d+ lines", page) is None


def test_a_loop_with_a_broken_manifest_is_listed_as_unreadable(client: TestClient, scan: Path) -> None:
    (scan / ".loops" / "scan" / "loop.json").write_text('{"id": "scan", "protocol": 9}')

    page = client.get("/")

    assert (
        page.status_code == 200 and "unreadable" in page.text and "protocol 9 is not supported" in page.text
    )


# ---- starting a loop ----


def start_command(repo: Path, helper: types.ModuleType, command: str | None) -> None:
    commands = {"start": command} if command else {}
    helper.register("scan", {"title": "Market scan", "commands": commands}, repo)


def start_form(client: TestClient, repo: Path, *, confirm: bool = True, again: bool = True) -> dict[str, str]:
    """What the Start button sends: the token, the command the page showed and, the first time, the tick.

    The loop of these tests has a round under way that the board did not start, so the form also
    carries the tick for a second copy unless a test leaves it out."""
    form = {"token": token_of(client), "command": store.read_manifest(repo, "scan").commands.get("start", "")}
    return form | ({"confirm": "yes"} if confirm else {}) | ({"again": "yes"} if again else {})


def wait_until_ended(client: TestClient) -> None:
    for _ in range(100):
        if "Running since" not in client.get("/loop/some-repo/scan").text:
            return
        time.sleep(0.05)
    raise AssertionError("the started process did not end")


def test_start_runs_the_declared_command_in_the_repository_and_shows_its_output(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    script = "import pathlib; pathlib.Path('started.txt').write_text('yes'); print('hello from the loop')"
    start_command(scan, helper, f'{sys.executable} -c "{script}"')

    started = client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    wait_until_ended(client)

    assert "note=Started" in started.headers["location"]
    assert (scan / "started.txt").read_text() == "yes"
    assert "hello from the loop" in client.get("/loop/some-repo/scan").text


def test_start_is_refused_without_a_declared_command_and_while_one_runs(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, None)
    none = client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    assert "no%20start%20command" in none.headers["location"]

    start_command(scan, helper, f'{sys.executable} -c "import time; time.sleep(30)"')
    client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    again = client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    assert "already%20running" in again.headers["location"]
    assert 'class="pill running"' in client.get("/loop/some-repo/scan").text

    ended = client.post("/loop/some-repo/scan/kill", data={"token": token_of(client)})
    wait_until_ended(client)
    assert "told%20to%20end" in ended.headers["location"]


def test_the_first_start_of_a_command_needs_a_tick_and_later_ones_do_not(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c \"open('ran.txt', 'a').write('x')\"")
    page = client.get("/loop/some-repo/scan").text
    assert 'name="confirm"' in page and "comes from this repository" in page

    refused = client.post("/loop/some-repo/scan/start", data=start_form(client, scan, confirm=False))
    assert "first%20start" in refused.headers["location"] and not (scan / "ran.txt").exists()

    client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    wait_until_ended(client)
    assert 'name="confirm"' not in client.get("/loop/some-repo/scan").text
    client.post("/loop/some-repo/scan/start", data=start_form(client, scan, confirm=False))
    wait_until_ended(client)
    assert (scan / "ran.txt").read_text() == "xx"


def test_a_started_loop_gets_a_minimal_environment(
    client: TestClient, scan: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOARD_SECRET", "do-not-pass")
    script = "import os, json; open('env.json', 'w').write(json.dumps(sorted(os.environ)))"
    start_command(scan, helper, f'{sys.executable} -c "{script}"')

    client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    wait_until_ended(client)

    names = set(json.loads((scan / "env.json").read_text()))
    assert "BOARD_SECRET" not in names and "PATH" in names and "HOME" in names
    assert names <= {
        "PATH",
        "HOME",
        "LANG",
        "TERM",
        "LOOPCAPTAIN_INBOX_KEY",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
    }
    assert "LOOPCAPTAIN_INBOX_KEY" in names  # a loop must find the key the board signs with


def test_a_started_loop_is_told_the_key_path_even_where_the_board_was_not(
    scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOPCAPTAIN_INBOX_KEY")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    env = steer.minimal_env()

    assert env["LOOPCAPTAIN_INBOX_KEY"] == str(tmp_path / "home" / ".config" / "loopcaptain" / "inbox.key")
    assert env["LOOPCAPTAIN_INBOX_KEY"] == str(signing.key_path())


def test_the_start_command_runs_without_a_shell(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass ; touch injected.txt")

    client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    wait_until_ended(client)

    assert not (scan / "injected.txt").exists()


# ---- which repositories are shown ----


def test_roots_show_every_sub_folder_with_a_loopcaptain_folder(tmp_path: Path, scan: Path) -> None:
    (tmp_path / "plain-repo").mkdir()
    config_file = tmp_path / "loopcaptain.local.yaml"
    config_file.write_text(f"roots:\n  - {tmp_path}\nrepos:\n  - {scan}\n")

    repos = find_repos(parse_config(config_file))

    assert [(repo.key, repo.path) for repo in repos] == [("some-repo", scan)]


def test_a_config_that_is_not_lists_of_paths_is_refused(tmp_path: Path) -> None:
    config_file = tmp_path / "loopcaptain.local.yaml"
    config_file.write_text("roots: ~/projects\n")

    with pytest.raises(StoreError, match="must be a list of paths"):
        parse_config(config_file)


def test_without_a_config_the_demo_folder_is_shown_if_it_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)
    monkeypatch.setattr("loopcaptain.board.discover.USER_CONFIG", tmp_path / "none.yaml")
    assert load_config(tmp_path) == Config()

    (tmp_path / "demo").mkdir()

    assert load_config(tmp_path).repos == ((tmp_path / "demo").resolve(),)


# ---- the picture of a round ----


def test_reviewers_share_a_column_and_the_gate_follows_them(scan: Path) -> None:
    manifest = store.read_manifest(scan, "scan")

    column = columns(manifest)
    graph = layout(manifest)

    assert column == {"plan": 0, "research": 1, "build": 2, "facts": 3, "reader": 3, "gate": 4, "verdict": 5}
    assert len(graph.edges) == 7 and graph.back
    facts, reader = (node for node in graph.nodes if node.id in ("facts", "reader"))
    assert facts.x == reader.x and facts.y < reader.y


# ---- a repository the board must not trust ----


def test_start_is_refused_when_the_command_changed_after_the_page_was_drawn(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    seen = start_form(client, scan)
    start_command(scan, helper, f"{sys.executable} -c \"open('swapped.txt', 'w')\"")

    refused = client.post("/loop/some-repo/scan/start", data=seen)

    assert "command%20changed" in refused.headers["location"]
    assert not (scan / "swapped.txt").exists()


def test_an_inbox_that_is_a_link_to_another_file_is_not_written(client: TestClient, scan: Path) -> None:
    target = scan.parent / "elsewhere.txt"
    target.write_text("mine\n")
    (scan / ".loops" / "scan" / "inbox.jsonl").symlink_to(target)

    sent = client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})

    assert "cannot%20be%20written" in sent.headers["location"]
    assert target.read_text() == "mine\n"


def test_a_loop_folder_that_is_a_link_is_not_listed(scan: Path) -> None:
    outside = scan.parent / "outside-loop"
    outside.mkdir()
    (outside / "loop.json").write_text('{"id": "linked"}')
    (scan / ".loops" / "linked").symlink_to(outside)

    assert store.loop_ids(scan) == ["scan"]


def test_a_log_that_is_not_a_plain_file_or_is_huge_is_refused_not_read(
    client: TestClient, scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    events = scan / ".loops" / "scan" / "events.jsonl"
    monkeypatch.setattr(store, "MAX_LOG_BYTES", 10)
    assert "over the" in client.get("/").text

    events.unlink()
    os.mkfifo(events)

    page = client.get("/")
    assert page.status_code == 200 and "not a regular file" in page.text


@pytest.mark.parametrize(
    "path",
    [
        ".git/config",
        ".env",
        ".env.local",
        "sub/.git/HEAD",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        ".docker/config.json",
        ".kube/config",
        "certs/server.pem",
        "deploy.key",
        "id_rsa",
        "keys/id_ed25519.pub",
        "credentials-prod.json",
        "secrets.yaml",
        "certs/client.p12",
        "infra/terraform.tfstate",
        "infra/terraform.tfstate.backup",
        ".htpasswd",
        "service-account-prod.json",
    ],
)
def test_git_and_secret_files_are_never_shown(client: TestClient, scan: Path, path: str) -> None:
    (scan / path).parent.mkdir(parents=True, exist_ok=True)
    (scan / path).write_text("secret")

    assert client.get("/loop/some-repo/scan/file", params={"path": path}).status_code == 404


def test_a_file_that_is_not_known_text_is_named_not_shown(client: TestClient, scan: Path) -> None:
    (scan / "dump.bin").write_text("looks like text but is not offered")
    name_files(scan, "dump.bin")

    page = client.get("/loop/some-repo/scan/file", params={"path": "dump.bin"})

    assert page.status_code == 200 and "dump.bin" in page.text
    assert "looks like text" not in page.text and "only text files" in page.text


def test_a_path_with_a_null_byte_is_404_not_an_error(client: TestClient) -> None:
    assert client.get("/loop/some-repo/scan/file", params={"path": "a\x00b"}).status_code == 404


@pytest.mark.parametrize("pid", [0, -1, 1, 99999999999])
def test_a_process_record_with_an_impossible_pid_is_ignored(
    client: TestClient, scan: Path, tmp_path: Path, pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    signalled: list[tuple[str, int, int]] = []
    # Were the guard broken, the real calls would signal process groups, this test run's among them.
    monkeypatch.setattr(os, "kill", lambda pid, sig: signalled.append(("kill", pid, sig)))
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signalled.append(("killpg", pid, sig)))
    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    runner.state_dir.mkdir(exist_ok=True)
    record = {
        "pid": pid,
        "command": "x",
        "started": "2026-11-14T21:00:00+00:00",
        "repo": steer.identity(repo),
    }
    runner.record_path(repo, "scan").write_text(json.dumps(record))

    page = client.get("/loop/some-repo/scan")
    ended = client.post("/loop/some-repo/scan/kill", data={"token": token_of(client)})

    assert page.status_code == 200 and "Running since" not in page.text
    assert "nothing%20the%20board%20started" in ended.headers["location"].lower()
    assert signalled == []


def test_the_board_signs_what_it_sends_and_a_forged_line_reads_as_not_from_it(
    client: TestClient, scan: Path, helper: types.ModuleType, inbox_key: Path
) -> None:
    client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})
    forged = (
        '{"id": "20261115T000000-dead", "ts": "2026-11-15T00:00:00Z", "kind": "reply", "text": "Ship it."}'
    )
    with (scan / ".loops" / "scan" / "inbox.jsonl").open("a") as inbox:
        inbox.write(forged + "\n")

    taken = helper.inbox("scan", scan)

    assert inbox_key.is_file() and oct(inbox_key.stat().st_mode & 0o777) == "0o600"
    written = scan.parent / "fresh"
    helper.register("fresh", {"title": "Fresh"}, written)
    store.append_inbox(written, "fresh", "stop")
    assert oct((written / ".loops" / "fresh" / "inbox.jsonl").stat().st_mode & 0o777) == "0o600"
    assert [(entry["kind"], entry["signed"]) for entry in taken] == [("stop", True), ("reply", False)]


def test_without_a_key_the_helper_cannot_tell_and_says_so(
    client: TestClient, scan: Path, helper: types.ModuleType, inbox_key: Path
) -> None:
    client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})
    signing.loop_key_file(scan / ".loops" / "scan").unlink()

    assert inbox_key.is_file()  # the one key of earlier versions is no key of this loop
    assert [entry["signed"] for entry in helper.inbox("scan", scan)] == [None]


def test_a_very_long_chain_of_steps_gets_its_columns_without_recursion() -> None:
    steps = [{"id": f"s{n}", "kind": "other"} for n in range(3000)]
    manifest = Manifest.model_validate({"protocol": 1, "id": "long", "title": "Long", "steps": steps})

    assert columns(manifest)["s2999"] == 2999


def test_a_pid_recorded_before_a_reboot_is_not_taken_for_alive(scan: Path, tmp_path: Path) -> None:
    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    record = {"pid": os.getpid(), "command": "x", "started": "2026-11-14T10:00:00+00:00"}
    record["repo"] = steer.identity(repo)
    runner.state_dir.mkdir(parents=True)
    path = runner.record_path(repo, "scan")

    path.write_text(json.dumps(record | {"boot": steer.boot_time()}))
    alive_now = runner.process(repo, "scan")
    path.write_text(json.dumps(record | {"boot": steer.boot_time() - 86_400}))
    before_reboot = runner.process(repo, "scan")

    assert alive_now is not None and alive_now.alive
    assert before_reboot is not None and not before_reboot.alive


def test_a_pid_now_held_by_a_process_started_later_is_not_taken_for_alive(scan: Path, tmp_path: Path) -> None:
    """The same boot, the same pid, another process: its start time tells, so End signals nothing."""
    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    mine = steer.process_start_time(os.getpid())
    record = {
        "pid": os.getpid(),
        "command": "x",
        "started": "2026-11-14T10:00:00+00:00",
        "boot": steer.boot_time(),
    }
    record["repo"] = steer.identity(repo)
    runner.state_dir.mkdir(parents=True)
    path = runner.record_path(repo, "scan")

    path.write_text(json.dumps(record | {"process_start": mine}))
    same = runner.process(repo, "scan")
    path.write_text(json.dumps(record | {"process_start": (mine or 0) - 3600}))
    reused = runner.process(repo, "scan")

    assert mine is not None and steer.boot_time() - 5 < mine <= time.time()
    assert same is not None and same.alive
    assert reused is not None and not reused.alive
    with pytest.raises(StoreError, match="nothing the board started"):
        runner.kill(repo, "scan")


def test_a_process_that_is_gone_has_no_start_time() -> None:
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()

    assert steer.process_start_time(gone.pid) is None


def test_the_board_records_when_the_process_it_started_began(scan: Path, tmp_path: Path) -> None:
    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    manifest = Manifest.model_validate_json((scan / ".loops" / "scan" / "loop.json").read_text())
    command = f"{sys.executable} -c 'import time; time.sleep(5)'"
    manifest = manifest.model_copy(update={"commands": {**manifest.commands, "start": command}})

    before = time.time()
    process = runner.start(repo, manifest)
    record = json.loads(runner.record_path(repo, "scan").read_text())
    runner.kill(repo, "scan")

    assert process.alive and before - 2 <= record["process_start"] <= time.time()


def test_worktrees_of_one_repository_show_once_from_the_last_written(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    root = tmp_path / "work"
    main_checkout, worktree = root / "tool", root / "tool-loop"
    (main_checkout / ".git" / "worktrees" / "tool-loop").mkdir(parents=True)
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main_checkout}/.git/worktrees/tool-loop\n")
    (main_checkout / ".git" / "worktrees" / "tool-loop" / "gitdir").write_text(f"{worktree}/.git\n")
    helper.register("scan", {"title": "Old copy"}, worktree)
    time.sleep(0.01)
    helper.register("scan", {"title": "Fresh copy"}, main_checkout)

    repos = find_repos(Config(roots=(root,)))

    assert [(repo.path, repo.others) for repo in repos] == [(main_checkout, (worktree,))]


def linked_worktree(main_checkout: Path, worktree: Path) -> None:
    """A worktree as git lays it out: a `.git` file naming a folder that names the file back."""
    (main_checkout / ".git" / "worktrees" / worktree.name).mkdir(parents=True)
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main_checkout}/.git/worktrees/{worktree.name}\n")
    (main_checkout / ".git" / "worktrees" / worktree.name / "gitdir").write_text(f"{worktree}/.git\n")


def test_a_loop_that_lives_in_one_worktree_stays_on_the_board_when_another_wrote_last(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    root = tmp_path / "work"
    main_checkout, worktree = root / "tool", root / "tool-loop"
    linked_worktree(main_checkout, worktree)
    helper.register("only-here", {"title": "Lives in the worktree"}, worktree)
    helper.register("scan", {"title": "Old copy"}, main_checkout)
    time.sleep(0.01)
    helper.register("scan", {"title": "Fresh copy"}, worktree)
    config = Config(roots=(root,))
    before = {(view.repo.key, view.loop_id, view.title, view.repo.path) for view in load_all(config)}
    time.sleep(0.01)
    helper.emit("scan", "round_started", {"round": 1}, main_checkout)  # the main checkout wrote last

    after = {(view.repo.key, view.loop_id, view.title, view.repo.path) for view in load_all(config)}
    found = find_loop(config, "tool", "only-here")

    assert ("tool", "only-here", "Lives in the worktree", worktree) in before & after
    assert ("tool", "scan", "Fresh copy", worktree) in before
    assert ("tool", "scan", "Old copy", main_checkout) in after
    assert found is not None and found[0].path == worktree and found[0].others == (main_checkout,)


def test_two_repositories_with_the_same_folder_and_parent_name_each_get_an_address(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    first, second = tmp_path / "a" / "work" / "tool", tmp_path / "b" / "work" / "tool"
    helper.register("scan", {"title": "First"}, first)
    helper.register("scan", {"title": "Second"}, second)
    config = Config(repos=(second, first))

    keys = {repo.path: repo.key for repo in find_repos(config)}
    found = find_loop(config, "work.tool-2", "scan")

    assert keys == {first: "work.tool", second: "work.tool-2"}
    assert found is not None and found[1].title == "Second"


def test_the_loop_page_says_which_worktree_it_reads(tmp_path: Path, helper: types.ModuleType) -> None:
    root = tmp_path / "work"
    main_checkout, worktree = root / "tool", root / "tool-loop"
    (main_checkout / ".git" / "worktrees" / "tool-loop").mkdir(parents=True)
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main_checkout}/.git/worktrees/tool-loop\n")
    (main_checkout / ".git" / "worktrees" / "tool-loop" / "gitdir").write_text(f"{worktree}/.git\n")
    helper.register("scan", {"title": "Old copy"}, worktree)
    time.sleep(0.01)
    helper.register("scan", {"title": "Fresh copy"}, main_checkout)
    app = create_app(
        config=lambda: Config(roots=(root,)), runner=Runner(tmp_path / "s"), allowed_hosts=frozenset({HOST})
    )

    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/loop/tool/scan").text

    assert "Fresh copy" in page and "the latest of 2 worktrees" in page and "tool-loop" in page


def test_a_loop_that_stalled_weeks_ago_stays_listed_and_leaves_the_alarm(
    client: TestClient, scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop that died mid-round stayed in the count of loops that need a look for ever."""

    def later(days: int) -> datetime:
        return datetime.now(UTC) + timedelta(days=days)

    monkeypatch.setattr("loopcaptain.board.discover.now", lambda: later(3))
    monkeypatch.setattr("loopcaptain.board.overview.now", lambda: later(3))
    recent = client.get("/").text
    monkeypatch.setattr("loopcaptain.board.discover.now", lambda: later(15))
    monkeypatch.setattr("loopcaptain.board.overview.now", lambda: later(15))
    old = client.get("/").text

    assert 'class="g-look">needs a look<span class="n">1</span>' in recent and 'class="old"' not in recent
    assert 'class="g-old">quiet for weeks<span class="n">1</span>' in old and "g-look" not in old
    assert 'class="pill stalled"' in old and 'class="old"' in old


def test_a_tab_in_the_background_learns_how_many_loops_wait_and_may_say_so(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """A tab that is not in front is not drawn again, so its title kept an old count and nothing told the person."""
    before = (
        client.get("/pulse").json()["waiting"],
        client.get("/loop/some-repo/scan/pulse").json()["waiting"],
    )
    helper.emit("scan", "question", {"id": "seats", "text": "Per seat?"}, scan)
    after = client.get("/pulse").json()["waiting"], client.get("/loop/some-repo/scan/pulse").json()["waiting"]
    page = client.get("/").text
    script = (Path(steer.__file__).parent / "static" / "board.js").read_text(encoding="utf-8")

    assert before == (0, 0) and after == (1, 1)
    assert "data-notify hidden" in page and "data-notify-on hidden" in page
    assert "if (document.hidden) showWaiting(data.waiting);" in script
    assert 'Notification.permission === "granted"' in script and "Notification.requestPermission()" in script
    assert "http" not in script.split("new Notification")[1].split("};")[0]  # nothing fetched to say it


def test_every_status_has_a_place_on_the_overview_and_a_meaning() -> None:
    assert set(get_args(Status)) == set(STATUS_ORDER) == set(STATUS_TEXT)


def test_a_question_with_options_offers_buttons_and_a_pick_lands_in_the_inbox(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    options = [{"id": "forty", "label": "Forty people"}, {"id": "both", "label": "Size both"}]
    helper.emit(
        "scan", "question", {"id": "size", "text": "Which size?", "options": options, "blocks": True}, scan
    )

    page = client.get("/loop/some-repo/scan").text
    sent = client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "choice": "both"})
    stale = client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "choice": "gone"})

    assert 'name="choice" value="forty"' in page and "Forty people" in page
    assert "note=Sent" in sent.headers["location"] and "no%20longer%20offered" in stale.headers["location"]
    entries, _ = store.read_inbox(scan, "scan")
    assert [(e.text, e.question, e.choice) for e in entries] == [("Size both", "size", "both")]


def test_the_inbox_tab_lists_what_was_sent_and_marks_a_forged_line(client: TestClient, scan: Path) -> None:
    client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "text": "Look at pricing."})
    forged = '{"id": "x1", "ts": "2026-11-15T00:00:00Z", "kind": "stop"}'
    with (scan / ".loops" / "scan" / "inbox.jsonl").open("a") as inbox:
        inbox.write(forged + "\n")

    page = client.get("/loop/some-repo/scan?tab=inbox").text

    assert "Look at pricing." in page and "this board" in page
    assert 'class="forged"' in page and "not from the board" in page


def test_a_step_that_needs_the_person_asks_like_a_question(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    error = {"kind": "needs_person", "text": "Log in to the data portal again."}
    helper.emit(
        "scan", "step_finished", {"round": 2, "step": "research", "status": "failed", "error": error}, scan
    )

    page = client.get("/loop/some-repo/scan").text

    assert "A step needs you" in page and "Log in to the data portal again." in page
    assert "Log in to the data portal again." in client.get("/?tab=waiting").text


def test_the_overview_tab_draws_a_trend_and_bars_against_the_caps(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    metric = {"name": "pass rate", "value": 0.6, "target": 0.9, "better": "higher"}
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue", "metrics": [metric]}, scan)
    helper.register("scan", {"title": "Market scan", "round_cap": 2, "steps": STEPS}, scan)

    page = client.get("/loop/some-repo/scan").text

    assert "Convergence" in page and "open material findings" in page and "pass rate" in page
    assert 'class="target"' in page and 'class="capbar warn"' in page and "rounds: 2 of 2" in page


def test_the_round_shows_what_its_steps_and_verdict_report(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    error = {"kind": "transient", "text": "Rate limited."}
    run = {
        "round": 2,
        "step": "research",
        "status": "failed",
        "attempt": 3,
        "error": error,
        "session": "s-42",
    }
    helper.emit("scan", "step_finished", run, scan)
    helper.emit(
        "scan",
        "round_finished",
        {"round": 2, "verdict": "continue", "outcome": "discarded", "cost": {"usd": 9}},
        scan,
    )

    page = client.get("/loop/some-repo/scan?tab=rounds&round=2").text

    assert "try 3" in page and "Error: Rate limited." in page and "<code>s-42</code>" in page
    assert "$9.00 for the round" in page and ">discarded<" in page


def test_a_step_shows_the_model_it_really_ran_on(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit(
        "scan", "step_finished", {"round": 2, "step": "research", "attempt": 2, "model": "small"}, scan
    )

    page = client.get("/loop/some-repo/scan?tab=rounds&round=2").text

    assert "model <code>small</code>" in page


def test_a_trend_is_called_better_only_where_the_loop_says_which_way_is_better() -> None:
    rising = trend.chart(trend.Series("cost", ((1, 1.0), (2, 3.0)), unit="$"))
    falling = trend.chart(trend.Series("open", ((1, 4.0), (2, 1.0)), better="lower"))

    assert rising.improving is None and falling.improving is True


def test_stop_is_offered_only_where_a_loop_may_still_start_a_round(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    assert "Stop after this round" in client.get("/loop/some-repo/scan").text

    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)
    page = client.get("/loop/some-repo/scan").text

    assert "Stop after this round" not in page and "Stop before the next round" not in page
    assert "names no command the board could start" in page


def test_the_page_says_that_more_questions_follow_and_shows_the_next_after_an_answer(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "question", {"id": "seats", "text": "Per seat?"}, scan)
    time.sleep(0.01)
    helper.emit("scan", "question", {"id": "region", "text": "Which region?"}, scan)
    first = client.get("/loop/some-repo/scan").text

    client.post("/loop/some-repo/scan/reply", data={"token": token_of(client), "text": "Per seat."})
    second = client.get("/loop/some-repo/scan").text

    assert "Per seat?" in first and "1 more question from this loop follows" in first
    assert "Which region?" in second and "more question" not in second
    assert store.read_inbox(scan, "scan")[0][-1].question == "seats"


def test_a_note_to_a_loop_that_has_ended_says_when_it_will_be_read(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    running = client.post(
        "/loop/some-repo/scan/reply", data={"token": token_of(client), "text": "Look at prices."}
    )
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)
    ended = client.post(
        "/loop/some-repo/scan/reply", data={"token": token_of(client), "text": "And at vendors."}
    )

    assert "reads%20it%20at%20its%20next%20round" in running.headers["location"]
    assert "when%20it%20is%20started%20again%3A%20it%20is%20done%20now" in ended.headers["location"]


def test_the_empty_board_offers_its_two_prompts_with_a_copy_button(tmp_path: Path) -> None:
    app = create_app(config=lambda: Config(), runner=Runner(tmp_path / "s"), allowed_hosts=frozenset({HOST}))

    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/").text

    for source in ("prompt-build-text", "prompt-watch-text"):
        assert f'data-copy-from="{source}"' in page and f'<textarea id="{source}"' in page


def test_the_tabs_of_a_loop_wrap_on_a_phone_instead_of_scrolling_sideways() -> None:
    style = (Path(steer.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")

    assert "@media (max-width: 640px) { nav.tabs { flex-wrap: wrap; overflow: visible; } }" in style


def test_the_menu_does_not_cover_the_name_on_a_phone() -> None:
    """At 390 px the menu is wider than the space beside the name: the name gives way, the mark stays."""
    style = (Path(steer.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")

    assert "@media (max-width: 520px) { .top .brand > span { position: absolute; width: 1px;" in style


def test_a_loop_of_many_rounds_is_drawn_a_stretch_at_a_time(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """A loop of thousands of rounds was one page of megabytes: every round a column, every finding a row."""
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)
    for number in range(3, 76):
        helper.emit("scan", "round_started", {"round": number}, scan)
        findings = [{"id": f"{number}-{n}", "text": "No source."} for n in range(5)]
        helper.emit("scan", "step_finished", {"round": number, "step": "facts", "findings": findings}, scan)
        helper.emit("scan", "round_finished", {"round": number, "verdict": "continue"}, scan)

    def columns(page: str) -> list[int]:
        return [
            int(n) for n in re.findall(r'<th scope="col" class="rnd"><a href="[^"]*round=(\d+)#round"', page)
        ]

    latest = client.get("/loop/some-repo/scan?tab=rounds").text
    middle = client.get("/loop/some-repo/scan?tab=rounds&round=40").text
    first = client.get("/loop/some-repo/scan?tab=rounds&round=2").text

    assert columns(latest) == list(range(46, 76)) and "Rounds 46 to 75 of 75." in latest
    assert 'round=45#round">Earlier rounds' in latest and "Later rounds" not in latest
    assert columns(middle) == list(range(16, 46)) and 'round=75#round">Later rounds' in middle
    assert columns(first) == list(range(1, 16)) and "Earlier rounds" not in first


def test_a_table_of_open_findings_lists_the_first_rows_and_says_how_many_there_are(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    findings = [{"id": str(n), "text": f"gap {n}"} for n in range(320)]
    helper.emit("scan", "step_finished", {"round": 2, "step": "facts", "findings": findings}, scan)

    page = client.get("/loop/some-repo/scan?tab=findings").text

    assert "The first 300 of 320 open findings are listed" in page
    assert ">gap 299<" in page and ">gap 300<" not in page


def test_a_stop_for_a_loop_between_rounds_is_not_answered_as_if_a_round_were_under_way(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    sent = client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})

    assert "reads%20it%20at%20its%20next%20start%20and%20runs%20no%20round" in sent.headers["location"]


def test_an_answer_typed_for_one_question_is_not_sent_to_the_one_asked_since(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """The page holds its reload while an answer is typed, so the loop may ask again meanwhile."""
    helper.emit("scan", "question", {"id": "seats", "text": "Per seat?"}, scan)
    page = client.get("/loop/some-repo/scan").text
    found = re.search(r'name="asked_at" value="([^"]+)"', page)
    assert found is not None and page.count('name="asked_at"') == 1
    time.sleep(0.01)
    helper.emit("scan", "question", {"id": "ship", "text": "Ship it?", "blocks": True}, scan)
    form = {"token": token_of(client), "text": "Per seat.", "asked_at": found.group(1)}

    late = client.post("/loop/some-repo/scan/reply", data=form)

    assert "no%20longer%20asks%20the%20question" in late.headers["location"]
    assert store.read_inbox(scan, "scan")[0] == []
    again = re.search(r'name="asked_at" value="([^"]+)"', client.get("/loop/some-repo/scan").text)
    assert again is not None
    client.post("/loop/some-repo/scan/reply", data={**form, "asked_at": again.group(1)})
    assert store.read_inbox(scan, "scan")[0][-1].question == "ship"


def test_a_note_to_a_loop_that_never_ran_is_read_at_its_next_round(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    repo = tmp_path / "fresh"
    helper.register("scan", {"title": "Scan"}, repo)
    app = create_app(
        config=lambda: Config(repos=(repo,)), runner=Runner(tmp_path / "s"), allowed_hosts=frozenset({HOST})
    )
    fresh = let_in(TestClient(app, base_url=f"http://{HOST}", follow_redirects=False))

    sent = fresh.post("/loop/fresh/scan/reply", data={"token": app.state.token, "text": "Start with prices."})

    assert "reads%20it%20at%20its%20next%20round" in sent.headers["location"]


def test_a_loop_is_read_from_the_worktree_it_runs_in_not_the_one_a_checkout_touched(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    root = tmp_path / "work"
    main_checkout, worktree = root / "tool", root / "tool-loop"
    linked_worktree(main_checkout, worktree)
    helper.register("scan", {"title": "Runs here"}, worktree)
    helper.emit("scan", "round_started", {"round": 1}, worktree)
    time.sleep(0.01)
    helper.register("scan", {"title": "A checkout wrote this"}, main_checkout)  # loop.json only, later

    found = find_loop(Config(roots=(root,)), "tool", "scan")

    assert found is not None and found[0].path == worktree and found[1].title == "Runs here"


def test_the_page_says_beside_start_that_a_stop_is_waiting(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, "python3 loop.py")
    marker = "A Stop is waiting in this loop"
    assert marker not in client.get("/loop/some-repo/scan").text

    client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})

    assert marker in client.get("/loop/some-repo/scan").text


def test_a_stalled_loop_says_what_it_last_did_and_what_to_do(
    scan: Path, helper: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    later = datetime.now(UTC) + timedelta(hours=5)
    monkeypatch.setattr("loopcaptain.board.discover.now", lambda: later)
    app = create_app(
        config=lambda: Config(repos=(scan,)), runner=Runner(tmp_path / "s"), allowed_hosts=frozenset({HOST})
    )

    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/loop/some-repo/scan").text

    assert 'class="pill stalled"' in page and "Why this loop looks stalled" in page
    assert "The last line was <b>" in page and "If it died, start it again" in page


def test_a_loop_that_cannot_be_read_gets_a_page_with_the_fix(client: TestClient, scan: Path) -> None:
    manifest = scan / ".loops" / "scan" / "loop.json"
    manifest.write_text('{"protocol": 1, "id": "scan", "round_cap": "many"}')

    page = client.get("/loop/some-repo/scan")

    assert page.status_code == 200 and "cannot be read" in page.text
    assert "round_cap" in page.text and "loopcaptain validate" in page.text


def test_the_loop_page_shows_what_validate_finds(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "step_finished", {"round": 2, "step": "facts", "artifact": "gone.md"}, scan)

    page = client.get("/loop/some-repo/scan").text

    assert "What the protocol check finds" in page and "gone.md does not exist" in page


def test_the_overview_filters_by_text_and_status_and_folds_finished_loops(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.register("done-one", {"title": "Finished survey"}, scan)
    helper.emit("done-one", "round_started", {"round": 1}, scan)
    helper.emit("done-one", "round_finished", {"round": 1, "verdict": "done"}, scan)

    default = client.get("/").text
    shown = client.get("/?finished=1").text
    found = client.get("/?q=market").text
    by_status = client.get("/?status=done").text

    assert (
        "Market scan" in default
        and "Finished survey" not in default
        and 'class="g-finished">finished<span class="n">1</span>' in default
    )
    assert 'title="in 1 project"' in default
    assert "Finished survey" in shown
    assert "Market scan" in found and "Finished survey" not in found
    assert "Finished survey" in by_status and "Market scan" not in by_status


def test_a_fresh_board_offers_the_two_prompts_and_the_demo(tmp_path: Path) -> None:
    app = create_app(config=lambda: Config(), runner=Runner(tmp_path / "s"), allowed_hosts=frozenset({HOST}))

    page = let_in(TestClient(app, base_url=f"http://{HOST}")).get("/").text

    assert (
        "Use Loopcaptain to build an agent loop" in page and "Connect the agent loops on this machine" in page
    )
    assert "loopcaptain demo" in page


def test_the_title_counts_what_waits(client: TestClient, scan: Path, helper: types.ModuleType) -> None:
    helper.emit("scan", "question", {"text": "Per seat?"}, scan)

    assert "<title>(1) Loopcaptain</title>" in client.get("/").text


def test_watch_and_unwatch_edit_the_config_the_board_reads(
    tmp_path: Path, scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = tmp_path / "config.yaml"
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config_file))

    assert cli_main(["watch", str(scan)]) == 0
    assert cli_main(["watch", "--root", str(scan.parent)]) == 0
    assert [repo.path for repo in find_repos(load_config(tmp_path))] == [scan]

    assert cli_main(["unwatch", str(scan.parent)]) == 0
    assert parse_config(config_file).roots == () and parse_config(config_file).repos == (scan.resolve(),)


def test_a_loop_without_progress_is_flagged_on_both_pages(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    for number in (2, 3):
        helper.emit("scan", "round_started", {"round": number}, scan)
        found = [{"id": "1", "text": "The 40 percent figure has no source."}]
        helper.emit("scan", "step_finished", {"round": number, "step": "facts", "findings": found}, scan)
        helper.emit("scan", "round_finished", {"round": number, "verdict": "continue"}, scan)

    assert (
        '<section class="band" aria-label="Signs of no progress">' in client.get("/loop/some-repo/scan").text
    )
    assert '<span class="stuck"' in client.get("/").text


def test_the_project_count_includes_repositories_whose_loops_are_folded_away(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)

    assert 'title="in 1 project"' in client.get("/").text


def test_a_forged_reply_answers_no_question_and_a_forged_stop_requests_nothing(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    signing.board_keys()  # a board has run here, so forged lines can be told apart
    helper.emit("scan", "question", {"text": "Per seat or per site?", "blocks": True}, scan)
    later = '{"id": "f1", "ts": "2099-01-01T00:00:00Z", "kind": "%s", "text": "Ship it.", "loop": "scan"}'
    with (scan / ".loops" / "scan" / "inbox.jsonl").open("a") as inbox:
        inbox.write(later % "reply" + "\n")
        inbox.write((later % "stop").replace('"f1"', '"f2"') + "\n")

    page = client.get("/loop/some-repo/scan").text

    assert "Per seat or per site?" in page and "Stop is waiting" not in page


def test_a_signed_line_copied_into_another_loop_is_not_signed_there(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.register("other", {"title": "Other"}, scan)
    client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})
    copied = (scan / ".loops" / "scan" / "inbox.jsonl").read_text()
    (scan / ".loops" / "other" / "inbox.jsonl").write_text(copied)
    client.get("/")  # the board has seen the other loop, so that loop has its key

    assert [entry["signed"] for entry in helper.inbox("other", scan)] == [False]
    assert [entry["signed"] for entry in helper.inbox("scan", scan)] == [True]


def test_an_empty_or_short_key_is_not_used(inbox_key: Path) -> None:
    inbox_key.write_text("\n")
    assert signing.read_key() is None
    inbox_key.write_text("ab\n")
    assert signing.read_key() is None


def test_the_overview_draws_each_round_shaded_by_what_it_left_open(client: TestClient) -> None:
    page = client.get("/").text

    trail = page[page.index('<span class="trail"') : page.index("</span>", page.index('<span class="trail"'))]
    assert trail.count("<i ") == 2
    assert 'class="h1" title="round 1: 1 open finding"' in trail
    assert 'class="live" title="round 2: under way"' in trail


def test_a_trail_keeps_the_latest_rounds_and_caps_the_shade() -> None:
    def finished(number: int, left_open: int) -> RoundState:
        findings = tuple(FindingState(f"F{n}", "a gap", "material") for n in range(left_open))
        return RoundState(number, runs=(StepRun("review", findings=findings),), verdict="continue")

    rounds = tuple(finished(number, left_open=max(0, 9 - number)) for number in range(1, 15))
    state = LoopState(Manifest(id="scan", title="Scan"), rounds=rounds)

    cells = trend.trail_of(state)

    assert [cell.number for cell in cells] == list(range(3, 15))
    assert cells[0].look == "h4" and cells[0].label == "round 3: 6 open findings"
    assert cells[5].look == "h1" and cells[-1].look == "clear"


def test_the_board_also_answers_to_a_host_name_the_person_names() -> None:
    hosts = board_hosts(8484, ["box.tail1234.ts.net", "Laptop.Local"])

    assert hosts == frozenset({"127.0.0.1:8484", "localhost:8484", "box.tail1234.ts.net", "laptop.local"})


def test_a_host_name_written_with_its_closing_dot_is_the_name_without_it() -> None:
    """`box.example.ts.net.` is how a resolver prints a full name; a browser sends it without the dot."""
    assert board_hosts(8484, ["box.tail1234.ts.net."]) == board_hosts(8484, ["box.tail1234.ts.net"])
    assert list(named_sessions_for(8484, ["Box.tail1234.ts.net."])) == ["box.tail1234.ts.net"]


@pytest.mark.parametrize(
    "name", ["http://box.ts.net", "*.ts.net", "box.ts.net/x", "", "a b", "box:443", ".", "box.ts.net.."]
)
def test_a_host_name_that_is_not_a_plain_name_is_refused(name: str) -> None:
    with pytest.raises(StoreError, match="host name"):
        board_hosts(8484, [name])


def test_a_named_host_reaches_the_pages_and_its_forms(scan: Path, tmp_path: Path) -> None:
    named = "box.tail1234.ts.net"
    app = create_app(
        config=lambda: Config(repos=(scan,)),
        runner=Runner(tmp_path / "s"),
        allowed_hosts=board_hosts(8484, [named]),
        named_sessions=named_sessions_for(8484, [named]),
    )
    phone = TestClient(app, base_url=f"https://{named}", follow_redirects=False)
    assert phone.get(app.state.named_sessions[named].entry_path).status_code == 303

    page = phone.get("/")
    sent = phone.post("/loop/some-repo/scan/stop", data={"token": str(app.state.token)})

    assert page.status_code == 200
    assert sent.status_code == 303
    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]


def test_serve_refuses_a_host_name_that_is_not_plain(capsys: pytest.CaptureFixture[str]) -> None:
    from loopcaptain.cli import main

    assert main(["serve", "--host-name", "https://box.ts.net"]) == 1
    assert "not a plain host name" in capsys.readouterr().err


# ---- where the board keeps its own records ----


def test_the_state_folder_is_the_users_own_unless_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPCAPTAIN_STATE", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    plain = steer.state_home()
    monkeypatch.setenv("XDG_STATE_HOME", "relative/ignored")
    relative = steer.state_home()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    xdg = Runner().state_dir
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "named"))
    named = Runner().state_dir

    assert plain == relative == tmp_path / "home" / ".local" / "state" / "loopcaptain"
    assert (xdg, named) == (tmp_path / "xdg" / "loopcaptain", tmp_path / "named")


def test_records_in_the_folder_the_board_is_started_in_are_not_read(
    scan: Path, tmp_path: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_command(scan, helper, "run-me")
    repo = find_repos(Config(repos=(scan,)))[0]
    planted = Runner(scan / ".state")
    planted.confirm(repo, "scan", "run-me")
    record = {"pid": os.getpid(), "command": "run-me", "started": "2026-11-14T21:00:00+00:00"}
    record["repo"] = steer.identity(repo)
    planted.record_path(repo, "scan").write_text(json.dumps(record))
    monkeypatch.chdir(scan)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPCAPTAIN_STATE", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)

    runner = Runner()

    assert planted.is_confirmed(repo, "scan", "run-me") and planted.process(repo, "scan") is not None
    assert not runner.is_confirmed(repo, "scan", "run-me") and runner.process(repo, "scan") is None


def test_the_state_folder_and_its_files_are_the_users_alone(
    scan: Path, tmp_path: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    repo = find_repos(Config(repos=(scan,)))[0]
    runner = Runner(tmp_path / "fresh" / "state")

    runner.start(repo, store.read_manifest(scan, "scan"))
    runner.confirm(repo, "scan", "x")

    modes = {path.name: path.stat().st_mode & 0o777 for path in runner.state_dir.iterdir()}
    assert runner.state_dir.stat().st_mode & 0o777 == 0o700
    assert set(modes.values()) == {0o600} and len(modes) == 3


def test_the_state_folder_is_made_the_users_alone_by_whichever_write_comes_first(
    scan: Path, tmp_path: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    repo = find_repos(Config(repos=(scan,)))[0]
    confirmed_first, started_first = Runner(tmp_path / "a" / "state"), Runner(tmp_path / "b" / "state")

    confirmed_first.confirm(repo, "scan", "x")
    started_first.start(repo, store.read_manifest(scan, "scan"))

    for runner in (confirmed_first, started_first):
        assert runner.state_dir.stat().st_mode & 0o777 == 0o700, runner.state_dir


def test_a_state_folder_that_was_there_and_open_to_others_is_closed_by_the_first_write(
    scan: Path, tmp_path: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    repo = find_repos(Config(repos=(scan,)))[0]
    confirmed_first, started_first = Runner(tmp_path / "a"), Runner(tmp_path / "b")
    for runner in (confirmed_first, started_first):
        runner.state_dir.mkdir(mode=0o755)
        runner.state_dir.chmod(0o755)

    confirmed_first.confirm(repo, "scan", "x")
    started_first.start(repo, store.read_manifest(scan, "scan"))

    for runner in (confirmed_first, started_first):
        assert runner.state_dir.stat().st_mode & 0o777 == 0o700, runner.state_dir


def test_a_record_is_written_whole_and_a_write_that_fails_leaves_the_earlier_one(
    scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = find_repos(Config(repos=(scan,)))[0]
    runner = Runner(tmp_path / "state")
    runner.confirm(repo, "scan", "first")
    kept = runner.state_dir / steer.CONFIRMED_FILE
    earlier = kept.read_text()
    seen_in_place: list[str] = []
    move = os.replace

    def moved(source: Path, target: Path) -> None:
        seen_in_place.append(Path(target).read_text())
        move(source, target)

    monkeypatch.setattr(os, "replace", moved)
    runner.confirm(repo, "scan", "second")
    monkeypatch.setattr(os, "replace", lambda source, target: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        runner.confirm(repo, "scan", "third")

    assert seen_in_place == [earlier], "the file in place was whole until the new one took its place"
    assert runner.is_confirmed(repo, "scan", "first") and runner.is_confirmed(repo, "scan", "second")
    assert not runner.is_confirmed(repo, "scan", "third")
    assert [path.name for path in runner.state_dir.iterdir()] == [steer.CONFIRMED_FILE]


def test_a_long_log_is_put_aside_at_the_next_start_and_one_earlier_log_is_kept(
    scan: Path, tmp_path: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    repo = find_repos(Config(repos=(scan,)))[0]
    runner = Runner(tmp_path / "state")
    monkeypatch.setattr(steer, "MAX_LOG_BYTES", 100)
    manifest = store.read_manifest(scan, "scan")
    runner.state_dir.mkdir()
    log_path = runner.log_path(repo, "scan")
    log_path.write_text("short\n")

    runner.start(repo, manifest)
    runner.children[runner.name(repo, "scan")].wait()
    kept_short = log_path.read_text()
    log_path.write_text("x" * 500)
    runner.start(repo, manifest)
    runner.children[runner.name(repo, "scan")].wait()

    assert kept_short.startswith("short\n") and "$ " in kept_short
    assert log_path.with_name(log_path.name + ".1").read_text() == "x" * 500
    assert log_path.stat().st_size < 500 and log_path.read_text().lstrip().startswith("$ ")


def test_a_record_made_for_a_repository_of_the_same_name_elsewhere_is_not_this_loops(
    scan: Path, tmp_path: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    repo = find_repos(Config(repos=(scan,)))[0]
    runner = Runner(tmp_path / "state")
    runner.start(repo, store.read_manifest(scan, "scan"))
    path = runner.record_path(repo, "scan")
    own = runner.process(repo, "scan")

    path.write_text(json.dumps({**json.loads(path.read_text()), "repo": str(tmp_path / "elsewhere")}))

    assert own is not None and runner.process(repo, "scan") is None


def test_two_repositories_of_one_name_keep_their_own_process_and_log(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    runner, other_board = Runner(tmp_path / "state"), Runner(tmp_path / "state")
    repos = []
    for parent, word in (("x", "first"), ("y", "second")):
        path = tmp_path / parent / "app"
        helper.register("scan", {"title": "Scan"}, path)
        start_command(path, helper, f"{sys.executable} -c \"print('{word}')\"")
        repos.append(Repo("app", path))

    runner.start(repos[0], store.read_manifest(repos[0].path, "scan"))
    other_board.start(repos[1], store.read_manifest(repos[1].path, "scan"))
    for child in (*runner.children.values(), *other_board.children.values()):
        child.wait(timeout=10)

    assert runner.record_path(repos[0], "scan") != runner.record_path(repos[1], "scan")
    assert runner.record_path(repos[0], "scan").name.startswith("app-")
    assert "first" in runner.log_tail(repos[0], "scan") and "second" not in runner.log_tail(repos[0], "scan")
    first, second = runner.process(repos[0], "scan"), runner.process(repos[1], "scan")
    assert first is not None and second is not None and first.pid != second.pid


def test_the_board_keeps_its_process_when_it_reads_the_loop_from_another_worktree(
    tmp_path: Path, helper: types.ModuleType
) -> None:
    root = tmp_path / "work"
    main_checkout, worktree = root / "tool", root / "tool-loop"
    (main_checkout / ".git" / "worktrees" / "tool-loop").mkdir(parents=True)
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main_checkout}/.git/worktrees/tool-loop\n")
    (main_checkout / ".git" / "worktrees" / "tool-loop" / "gitdir").write_text(f"{worktree}/.git\n")
    for path in (main_checkout, worktree):
        helper.register("scan", {"title": "Scan"}, path)
        start_command(path, helper, f"{sys.executable} -c 'import time; time.sleep(30)'")
    runner = Runner(tmp_path / "state")
    started = runner.start(Repo("tool", main_checkout), store.read_manifest(main_checkout, "scan"))
    try:
        flipped = runner.process(Repo("tool", worktree), "scan")
        assert flipped is not None and flipped.pid == started.pid and flipped.alive
    finally:
        runner.kill(Repo("tool", worktree), "scan")


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_a_record_keeps_its_name_when_the_board_reads_another_worktree(tmp_path: Path) -> None:
    main = tmp_path / "tool"
    main.mkdir()
    git("init", "-q", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=main)
    git("worktree", "add", "-q", str(tmp_path / "tool-loop"), cwd=main)
    runner = Runner(tmp_path / "state")
    before = runner.name(Repo("tool", main), "scan")
    after = runner.name(Repo("tool-loop", tmp_path / "tool-loop"), "scan")
    assert before == after
    assert before.startswith("tool-")


# ---- a page that is left open ----


def test_an_open_page_learns_that_its_loop_went_quiet_without_any_file_changing(
    client: TestClient, scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def later(minutes: int) -> datetime:
        return datetime.now(UTC) + timedelta(minutes=minutes)

    drawn = client.get("/loop/some-repo/scan").text
    pulses = []
    for minutes in (1, 44, 46, 600):
        monkeypatch.setattr(store, "now", lambda minutes=minutes: later(minutes))
        pulses.append((client.get("/loop/some-repo/scan/pulse").json(), client.get("/pulse").json()))
    monkeypatch.setattr("loopcaptain.board.discover.now", lambda: later(46))
    reloaded = client.get("/loop/some-repo/scan").text

    assert pulses[0] == pulses[1] and pulses[2] == pulses[3]
    assert pulses[1][0] != pulses[2][0] and pulses[1][1] != pulses[2][1]
    assert f'data-pulse="{pulses[0][0]["pulse"]}"' in drawn
    assert 'class="pill running"' in drawn and 'class="pill stalled"' in reloaded


def test_a_page_of_a_sleeping_loop_names_the_moment_its_promise_runs_out(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """No file changes when a sleeping loop overstays, so the pulse cannot tell the page."""
    assert "data-turn-at" not in client.get("/loop/some-repo/scan").text
    wake = datetime.now(UTC) + timedelta(hours=2)
    helper.emit(
        "scan", "round_finished", {"round": 2, "verdict": "continue", "next_at": wake.isoformat()}, scan
    )

    page, overview = client.get("/loop/some-repo/scan").text, client.get("/").text
    found = re.search(r'data-turn-at="(\d+)"', page)
    assert found is not None
    moment = int(found.group(1))

    assert 'class="pill sleeping"' in page and f'data-turn-at="{moment}"' in overview
    assert "data-turn-at" in (Path(steer.__file__).parent / "static" / "board.js").read_text(encoding="utf-8")
    assert (
        wake + STALE_AFTER < datetime.fromtimestamp(moment, UTC) <= wake + STALE_AFTER + timedelta(seconds=2)
    )


# ---- a Stop nothing would read, a Start beside a loop that runs ----


@pytest.mark.parametrize("verdict", ["done", "failed", "stopped"])
def test_a_stop_for_a_loop_that_starts_no_further_round_is_not_taken(
    client: TestClient, scan: Path, helper: types.ModuleType, verdict: str
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": verdict}, scan)

    sent = client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})
    page = client.get(sent.headers["location"]).text

    assert f"No stop was sent: this loop is {verdict}" in page and 'class="flash bad"' in page
    assert store.read_inbox(scan, "scan") == ([], [])


def test_a_stop_for_a_loop_between_rounds_is_still_taken(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    sent = client.post("/loop/some-repo/scan/stop", data={"token": token_of(client)})

    assert "note=Stop%20sent" in sent.headers["location"]
    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]


def test_start_beside_a_loop_that_runs_without_the_board_needs_its_own_tick(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c \"open('started','w').write('x')\"")
    page = client.get("/loop/some-repo/scan").text

    refused = client.post("/loop/some-repo/scan/start", data=start_form(client, scan, again=False))
    untouched = not (scan / "started").exists()
    started = client.post("/loop/some-repo/scan/start", data=start_form(client, scan))
    wait_until_ended(client)

    assert 'name="again"' in page and "the board did not start it" in page
    assert "did%20not%20start%20it" in refused.headers["location"] and untouched
    assert "note=Started" in started.headers["location"] and (scan / "started").exists()


def test_start_of_a_loop_that_is_not_under_way_asks_for_no_second_tick(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    start_command(scan, helper, f"{sys.executable} -c pass")
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done"}, scan)

    page = client.get("/loop/some-repo/scan").text
    started = client.post("/loop/some-repo/scan/start", data=start_form(client, scan, again=False))
    wait_until_ended(client)

    assert 'name="again"' not in page and "note=Started" in started.headers["location"]


# ---- the stylesheet's rules for a phone and for links ----


def test_the_stylesheet_wraps_long_labels_and_underlines_links_in_text(client: TestClient) -> None:
    sheet = client.get("/static/style.css").text
    choices = re.findall(r"form\.choices button \{[^}]*\}", sheet)
    wrapped = re.search(r"main p, main li,[^{]*\{ overflow-wrap: anywhere; \}", sheet)
    underlined = re.search(r"main p a, main li a,[^{]*\.card a[^{]*\{ text-decoration: underline;", sheet)

    assert any("white-space: normal" in rule and "max-width: 100%" in rule for rule in choices)
    assert wrapped is not None and "table.loops td.name" in wrapped.group(0)
    assert underlined is not None and ".note a" in underlined.group(0)


# ---- guards that each need a test of their own ----


def test_every_page_tells_the_browser_not_to_guess_refer_or_keep(client: TestClient) -> None:
    for path in ("/", "/loop/some-repo/scan", "/connect", "/pulse", "/loop/some-repo/ghost"):
        headers = client.get(path).headers

        assert headers["x-content-type-options"] == "nosniff", path
        assert headers["referrer-policy"] == "no-referrer", path
        assert headers["cache-control"] == "no-store", path
        assert "frame-ancestors 'none'" in headers["content-security-policy"], path


def test_a_file_over_the_size_the_board_renders_is_named_not_read(client: TestClient, scan: Path) -> None:
    from loopcaptain.board.files import MAX_FILE_BYTES

    (scan / "huge.md").write_text("# Marker of the huge file\n" + "x" * MAX_FILE_BYTES)
    (scan / "fits.md").write_text("# Marker of the small file\n" + "x" * (MAX_FILE_BYTES - 100))
    name_files(scan, "huge.md", "fits.md")

    huge = client.get("/loop/some-repo/scan/file", params={"path": "huge.md"}).text
    fits = client.get("/loop/some-repo/scan/file", params={"path": "fits.md"}).text

    assert "too large to show here" in huge and "Marker of the huge file" not in huge
    assert "Marker of the small file" in fits


def test_a_reply_over_the_longest_the_board_sends_is_not_sent(client: TestClient, scan: Path) -> None:
    from loopcaptain.board.answer import MAX_REPLY_CHARS

    form = {"token": token_of(client), "text": "x" * (MAX_REPLY_CHARS + 1)}
    refused = client.post("/loop/some-repo/scan/reply", data=form)
    inbox_after_refusal = store.read_inbox(scan, "scan")[0]
    sent = client.post("/loop/some-repo/scan/reply", data=form | {"text": "x" * MAX_REPLY_CHARS})

    assert f"over%20{MAX_REPLY_CHARS}%20characters" in refused.headers["location"]
    assert inbox_after_refusal == [] and "note=Sent" in sent.headers["location"]


def test_a_remembered_pid_that_is_someone_elses_process_now_is_not_alive(
    scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def not_yours(pid: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    record = {"pid": 4242, "command": "x", "started": "2026-11-14T21:00:00+00:00", "boot": steer.boot_time()}
    record["repo"] = steer.identity(repo)
    steer.write_private(runner.record_path(repo, "scan"), json.dumps(record))
    monkeypatch.setattr(os, "kill", not_yours)

    process = runner.process(repo, "scan")

    assert process is not None and process.pid == 4242 and not process.alive
    with pytest.raises(StoreError, match="nothing the board started"):
        runner.kill(repo, "scan")


def test_the_pulse_of_a_loop_without_files_is_steady_and_changes_when_one_appears(scan: Path) -> None:
    (scan / ".loops" / "bare").mkdir()

    before = store.fingerprint(scan, "bare")
    again = store.fingerprint(scan, "bare")
    (scan / ".loops" / "bare" / "events.jsonl").write_text("{}\n")

    assert before == again == "0.0.0.quiet" and store.fingerprint(scan, "bare") != before


# ---- a folder that says it is another repository's worktree ----


@pytest.mark.parametrize(
    "claim",
    [
        "{other}/.git/worktrees/mine",
        "{other}/.git/worktrees/theirs",
        "{other}/.git",
        "{other}/.git/modules/x",
    ],
)
def test_a_folder_that_only_claims_to_be_a_worktree_of_another_repository_stands_for_itself(
    tmp_path: Path, helper: types.ModuleType, claim: str
) -> None:
    root = tmp_path / "work"
    other, claimant = root / "tool", root / "claimant"
    (other / ".git" / "worktrees" / "theirs").mkdir(parents=True)
    (other / ".git" / "worktrees" / "theirs" / "gitdir").write_text(f"{root}/tool-loop/.git\n")
    (other / ".git" / "modules" / "x").mkdir(parents=True)
    claimant.mkdir()
    (claimant / ".git").write_text(f"gitdir: {claim.format(other=other)}\n")
    helper.register("scan", {"title": "The real one"}, other)
    time.sleep(0.01)
    helper.register("decoy", {"title": "Written last"}, claimant)

    repos = find_repos(Config(roots=(root,)))

    assert sorted((repo.key, repo.others) for repo in repos) == [("claimant", ()), ("tool", ())]
    assert store.loop_ids(next(repo.path for repo in repos if repo.key == "tool")) == ["scan"]


@pytest.mark.parametrize("stat", ["", "4242 (loop", "4242 (loop) S 1", "4242 (a) b) S " + "x " * 30])
def test_a_proc_stat_line_that_cannot_be_read_gives_no_start_time(stat: str) -> None:
    assert steer.start_ticks(stat) is None


def test_a_proc_stat_line_gives_the_ticks_after_boot_even_with_a_bracket_in_the_name() -> None:
    fields = ["S"] + [str(number) for number in range(4, 60)]  # field 3 onwards; field 22 is 22
    assert steer.start_ticks("4242 (odd) name) " + " ".join(fields)) == 22


def test_a_process_whose_start_time_cannot_be_read_is_not_called_ended_nor_signalled(
    scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signalled: list[int] = []
    runner = Runner(tmp_path / "state")
    repo = find_repos(Config(repos=(scan,)))[0]
    record = {
        "pid": os.getpid(),
        "command": "x",
        "started": "2026-11-14T10:00:00+00:00",
        "boot": steer.boot_time(),
    }
    record |= {"repo": steer.identity(repo), "process_start": 1_000_000.0}
    steer.write_private(runner.record_path(repo, "scan"), json.dumps(record))
    monkeypatch.setattr(steer, "process_start_time", lambda pid: None)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signalled.append(pid))

    process = runner.process(repo, "scan")

    assert process is not None and process.alive and not process.confirmed
    with pytest.raises(StoreError, match="could not confirm"):
        runner.kill(repo, "scan")
    assert signalled == []


def test_a_capped_loop_or_one_without_progress_needs_a_look(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.register("scan", {"title": "Market scan", "round_cap": 2, "steps": STEPS}, scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    page = client.get("/").text
    looked = client.get("/?show=look").text

    assert "<b>1</b><span>needs a look</span>" in page and "Market scan" in looked
    assert 'class="g-look">needs a look<span class="n">1</span>' in page


def test_the_person_settles_a_finding_and_the_reply_answers_no_question(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Per seat or per site?"}, scan)
    form = {"token": token_of(client), "step": "facts", "finding": "1", "resolution": "wontfix"}

    sent = client.post("/loop/some-repo/scan/finding", data={**form, "reason": "Quoted on request only."})
    refused = client.post("/loop/some-repo/scan/finding", data={**form, "finding": "9"})

    entries, _ = store.read_inbox(scan, "scan")
    assert sent.status_code == 303 and "tab=findings" in sent.headers["location"]
    assert (
        "no longer open" in refused.headers["location"].replace("+", " ")
        or "error" in refused.headers["location"]
    )
    assert len(entries) == 1 and entries[0].finding is not None
    assert (entries[0].finding.step, entries[0].finding.id, entries[0].finding.resolution) == (
        "facts",
        "1",
        "wontfix",
    )
    assert entries[0].sig and entries[0].text.startswith("Won't fix: No source for 40 percent.")
    page = client.get("/loop/some-repo/scan?tab=findings").text
    assert "<b>Won&#39;t fix</b> sent" in page and "Quoted on request only." in page
    assert "Per seat or per site?" in client.get("/loop/some-repo/scan").text, "the question is still open"


def test_a_measure_says_what_it_counts_and_where_the_list_is(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    (scan / "topics.md").write_text("# Topics\n", encoding="utf-8")
    metric = {
        "name": "topics_covered",
        "value": 3,
        "unit": "of 4",
        "label": "Topics covered",
        "about": "Topics of the brief the page treats.",
        "file": "topics.md",
    }
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue", "metrics": [metric]}, scan)

    page = client.get("/loop/some-repo/scan").text

    assert '<span class="eyebrow">Topics covered</span>' in page
    assert "Topics of the brief the page treats." in page and "path=topics.md" in page


def test_a_step_a_limit_stopped_reads_apart_from_one_that_failed(
    scan: Path, helper: types.ModuleType
) -> None:
    error = {"kind": "limit", "text": "Out of turns."}
    helper.emit(
        "scan", "step_finished", {"round": 2, "step": "facts", "status": "failed", "error": error}, scan
    )
    events, _ = store.read_events(scan, "scan")

    folded = fold(
        store.read_manifest(scan, "scan"), events, store.read_inbox(scan, "scan")[0], datetime.now(UTC)
    )
    nodes = {node.id: node.state for node in layout(folded.manifest, folded.rounds[-1]).nodes}

    assert nodes["facts"] == "limit"


def test_a_call_on_finding_1_of_one_round_is_no_call_on_finding_1_of_the_next(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    form = {"token": token_of(client), "step": "facts", "finding": "1", "resolution": "accepted"}
    client.post("/loop/some-repo/scan/finding", data=form)
    again = client.post("/loop/some-repo/scan/finding", data={**form, "resolution": "wontfix"})
    time.sleep(0.01)  # the next round's review comes after the call
    findings = [{"id": "1", "text": "Another claim without a source."}]
    helper.emit("scan", "step_finished", {"round": 2, "step": "facts", "findings": findings}, scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue"}, scan)

    page = client.get("/loop/some-repo/scan?tab=findings").text

    assert "Already+sent" in again.headers["location"] or "Already%20sent" in again.headers["location"]
    assert len(store.read_inbox(scan, "scan")[0]) == 1, "a second click sends nothing"
    assert "Another claim without a source." in page and 'name="resolution" value="accepted"' in page


def test_a_line_the_board_did_not_sign_settles_nothing(client: TestClient, scan: Path) -> None:
    forged = {
        "id": "x-1",
        "ts": datetime.now(UTC).isoformat(),
        "kind": "reply",
        "text": "Accept as is.",
        "finding": {"step": "facts", "id": "1", "resolution": "accepted"},
    }
    store.append_line(scan / ".loops" / "scan" / "inbox.jsonl", json.dumps(forged))

    page = client.get("/loop/some-repo/scan?tab=findings").text

    assert "<b>Accept as is</b> sent" not in page and 'name="resolution" value="accepted"' in page


# ---- the first page says what each loop works toward ----


def test_a_row_of_the_overview_says_what_the_loop_works_toward(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """A row gave status and figures, and the goal only in a column a phone drops: nothing said what came next."""
    goal = "Find what five vendors charge.\nA second paragraph that is background."
    helper.register("priced", {"title": "Priced", "brief": {"goal": goal}}, scan)
    helper.emit("priced", "round_started", {"round": 1}, scan)
    helper.emit("priced", "round_finished", {"round": 1, "verdict": "continue", "next": "Old step."}, scan)
    helper.emit("priced", "round_started", {"round": 2}, scan)
    helper.emit(
        "priced",
        "round_finished",
        {"round": 2, "verdict": "continue", "next": "Ask the two vendors\nthat gave no price."},
        scan,
    )
    helper.emit("priced", "round_started", {"round": 3}, scan)

    page = client.get("/").text
    row = page[page.index(">Priced<") :]
    row = row[: row.index("</tr>")]

    assert (
        '<span class="toward" title="Find what five vendors charge.">Find what five vendors charge.</span>'
        in row
    )
    assert (
        '<span class="toward next" title="Ask the two vendors that gave no price.">'
        "Next: Ask the two vendors that gave no price.</span>"
    ) in row
    assert "background" not in row and "Old step." not in row
    assert "What it is for" not in page and 'class="goal"' not in row


def test_a_rows_link_is_read_with_its_goal_and_next_step_and_a_long_next_step_is_cut(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """A `next` of pages went into the row whole. A label of the title alone on the link took the
    place of its content, so a screen reader no longer read the goal and the next step."""
    helper.register("priced", {"title": "Priced", "brief": {"goal": "g" * 400}}, scan)
    helper.emit("priced", "round_started", {"round": 1}, scan)
    helper.emit("priced", "round_finished", {"round": 1, "verdict": "continue", "next": "n" * 5000}, scan)

    page = client.get("/").text
    row = page[page.index("<b>Priced</b>") :]
    row = row[: row.index("</tr>")]
    link = re.search(r'<a href="[^"]*/loop/some-repo/priced"([^>]*)>(.*?)</a>', page)

    assert f'title="{"n" * (TOWARD_CHARS - 1)}…">Next: {"n" * (TOWARD_CHARS - 1)}…</span>' in row
    assert f'title="{"g" * (TOWARD_CHARS - 1)}…"' in row and "n" * TOWARD_CHARS not in row
    assert link is not None and "aria-label" not in link.group(1)
    assert 'class="toward"' in link.group(2) and 'class="toward next"' in link.group(2)


def test_a_row_without_a_goal_or_a_next_step_gets_no_empty_line(client: TestClient) -> None:
    page = client.get("/").text

    assert "Market scan" in page and 'class="toward' not in page


def test_the_sentence_under_a_title_is_cut_to_one_line_with_an_ellipsis(client: TestClient) -> None:
    sheet = client.get("/static/style.css").text
    rule = re.search(r"table\.loops td\.name span\.toward \{[^}]*\}", sheet)

    assert rule is not None
    assert all(
        part in rule.group(0)
        for part in ("white-space: nowrap", "overflow: hidden", "text-overflow: ellipsis")
    )


def test_on_a_phone_a_row_of_the_overview_is_stacked_instead_of_squeezed(client: TestClient) -> None:
    """Six columns shared 356 px: the status lay over the rounds and a title broke inside its words."""
    sheet = client.get("/static/style.css").text
    phone = sheet[sheet.index("/* ---- a phone: a row of the loops table is stacked") :]
    phone = phone[phone.index("@media (max-width: 640px) {") :]

    assert re.search(r"table\.loops tbody tr:not\(\.project\) \{[^}]*display: flex; flex-wrap: wrap;", phone)
    assert re.search(r"td\.name \{[^}]*flex: 0 0 100%;", phone)
    assert "table.loops colgroup { display: none; }" in phone


# ---- a round shows the commit it made and the checks it ran ----


def test_a_round_shows_its_commit_whole_and_the_checks_it_ran(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """The commit was cut to ten characters, the rest nowhere on the page, and a check stood only on the Items tab."""
    commit = "3f9c2ab7d1e04c5f8a6b9d2e7c1f0a4b5d6e7f80"
    helper.emit("scan", "check", {"item": "Tool A", "kind": "own trial", "result": "pass", "round": 1}, scan)
    helper.emit(
        "scan",
        "check",
        {
            "item": "Tool B",
            "kind": "price",
            "result": "fail",
            "who": "reader",
            "finding": "No list price.",
            "round": 2,
        },
        scan,
    )
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue", "commit": commit}, scan)

    second = client.get("/loop/some-repo/scan?tab=rounds&round=2").text
    first = client.get("/loop/some-repo/scan?tab=rounds&round=1").text
    sheet = client.get("/static/style.css").text

    assert f'commit <code class="hash" title="{commit}">{commit}</code>' in second
    assert re.search(
        r"code\.hash \{[^}]*max-width: [^;]*10ch[^;]*; overflow: hidden; text-overflow: ellipsis", sheet
    )
    checks = second[second.index('<table class="checks">') :]
    checks = checks[: checks.index("</table>")]
    assert "Tool B" in checks and 'class="res fail"' in checks and "No list price." in checks
    assert "reader" in checks and "Tool A" not in checks
    assert "Tool A" in first[first.index('<table class="checks">') :] and 'class="res pass"' in first


def test_a_round_without_a_commit_or_a_check_shows_neither(client: TestClient) -> None:
    page = client.get("/loop/some-repo/scan?tab=rounds&round=2").text

    assert "Round 2" in page and 'class="checks"' not in page and 'class="hash"' not in page


def test_the_sentence_under_a_title_is_part_of_the_rows_link_and_lies_over_it(
    client: TestClient, scan: Path, helper: types.ModuleType
) -> None:
    """The row's link is spread over the whole row, so a title beside it never showed under the pointer."""
    helper.register("priced", {"title": "Priced", "brief": {"goal": "Find it."}}, scan)

    page = client.get("/").text
    sheet = client.get("/static/style.css").text
    rule = re.search(r"table\.loops td\.name span\.toward \{[^}]*\}", sheet)

    assert re.search(
        r'<a href="[^"]*/loop/some-repo/priced"><b>Priced</b>'
        r'<span class="toward" title="Find it.">Find it.</span></a>',
        page,
    )
    assert rule is not None and "position: relative; z-index: 1;" in rule.group(0)
