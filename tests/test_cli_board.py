"""The board's commands on the command line: `serve`, `watch`, `unwatch` and `demo` say where things are."""

from __future__ import annotations

import ast
import json
import socket
import types
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from loopcaptain import cli
from loopcaptain.board.app import create_app
from loopcaptain.board.discover import Config, load_config, parse_config
from loopcaptain.board.steer import Runner
from loopcaptain.cli import main as cli_main
from loopcaptain.protocol import signing, store


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every call that would have started the server, which never starts."""
    calls: list[dict[str, Any]] = []

    def run(app: object, *, host: str, port: int, log_level: str) -> None:
        calls.append({"app": app, "host": host, "port": port})

    monkeypatch.setattr(uvicorn, "run", run)
    return calls


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_serve_says_in_one_line_where_the_board_is_and_what_it_watches(
    scan: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    port = free_port()

    assert cli_main(["serve", "--port", str(port)]) == 0

    out = capsys.readouterr().out
    key = served[0]["app"].state.session.key
    assert out.count("\n") == 1
    assert f"open http://127.0.0.1:{port}/enter?key={key}" in out
    assert "1 repository with loops" in out and "config.yaml" in out


def test_serve_prints_the_address_a_named_host_is_entered_by(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
) -> None:
    """A named host has a key of its own: the phone enters under its name, the laptop under the first line."""
    config = tmp_path / "config.yaml"
    config.write_text("repos: []\n", encoding="utf-8")  # a config that is there and sets no `notify:`
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    port = free_port()

    assert cli_main(["serve", "--port", str(port), "--host-name", "Box.tail1234.ts.net"]) == 0

    first, second = capsys.readouterr().out.splitlines()
    app = served[0]["app"]
    key = app.state.session.key
    named_key = app.state.named_sessions["box.tail1234.ts.net"].key
    assert key != named_key
    assert first.startswith(f"open http://127.0.0.1:{port}/enter?key={key} ")
    assert f"box.tail1234.ts.net, open https://box.tail1234.ts.net/enter?key={named_key} " in second
    assert key not in second
    assert second.endswith("(works once: valid until first opened or until the board stops)")
    phone = TestClient(app, base_url="https://box.tail1234.ts.net", follow_redirects=False)
    laptop = TestClient(app, base_url=f"http://127.0.0.1:{port}", follow_redirects=False)
    assert phone.get("/").status_code == 401
    assert phone.get(f"/enter?key={named_key}").status_code == 303
    assert phone.get("/").status_code == 200
    assert laptop.get(f"/enter?key={key}").status_code == 303
    assert laptop.get("/").status_code == 200


def test_serve_makes_the_inbox_key_before_the_board_opens(
    tmp_path: Path, inbox_key: Path, monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    """From its first minute a loop can tell the board's lines from any other: the key is there."""
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(tmp_path / "none.yaml"))

    assert not inbox_key.exists()
    cli_main(["serve", "--port", str(free_port())])

    assert inbox_key.is_file() and served


def test_the_board_listens_on_this_machine_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    port = free_port()

    cli_main(["serve", "--port", str(port)])

    assert [(call["host"], call["port"]) for call in served] == [("127.0.0.1", port)]


def test_the_served_board_answers_to_its_own_address_and_no_other_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    port = free_port()
    cli_main(["serve", "--port", str(port)])
    client = TestClient(served[0]["app"])

    codes = {
        host: client.get("/static/mark.svg", headers={"host": host}).status_code
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", f"other.example:{port}", "")
    }

    assert codes == {
        f"127.0.0.1:{port}": 200,
        f"localhost:{port}": 200,
        "127.0.0.1": 400,
        f"other.example:{port}": 400,
        "": 400,
    }


def test_serve_without_a_config_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)

    cli_main(["serve", "--port", str(free_port())])

    assert "0 repositories with loops, config: no config file" in capsys.readouterr().out


def test_a_taken_port_is_one_line_and_no_server(
    capsys: pytest.CaptureFixture[str], served: list[dict[str, Any]]
) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]

        code = cli_main(["serve", "--port", str(port)])

    said = capsys.readouterr()
    assert code == 1 and served == [] and said.out == ""
    assert said.err.count("\n") == 1 and f"port {port}" in said.err and "--port" in said.err
    assert "Traceback" not in said.err


def test_a_number_that_is_no_port_is_one_line_too(
    capsys: pytest.CaptureFixture[str], served: list[dict[str, Any]]
) -> None:
    assert cli_main(["serve", "--port", "99999"]) == 1
    assert served == [] and "port 99999" in capsys.readouterr().err


def test_the_demo_says_how_to_start_the_board_from_where_it_was_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    cli_main(["demo", "--target", str(tmp_path / "demo"), "--no-watch"])
    installed = capsys.readouterr().out
    (tmp_path / "Makefile").write_text("serve:\n")
    cli_main(["demo", "--target", str(tmp_path / "demo"), "--no-watch"])
    checkout = capsys.readouterr().out

    assert "`loopcaptain serve` and open the address it prints" in installed
    assert "`make serve` and open the address it prints" in checkout
    assert "8484" not in installed + checkout


def test_the_demo_run_through_uvx_says_to_start_the_board_through_uvx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UV", "uv")
    monkeypatch.setattr("sys.prefix", str(tmp_path / "cache" / "archive-v0" / "a1b2"))

    cli_main(["demo", "--target", str(tmp_path / "demo"), "--no-watch"])

    assert "`uvx loopcaptain serve` and open the address it prints" in capsys.readouterr().out


# ---- a wrong path says so ----


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder and a working folder of the test's own, with no config named."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "home"


def test_a_named_config_that_is_missing_is_an_error_not_another_config(
    scan: Path,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
) -> None:
    from loopcaptain.board.discover import load_config
    from loopcaptain.protocol.store import StoreError

    (home / ".config" / "loopcaptain").mkdir(parents=True)
    (home / ".config" / "loopcaptain" / "config.yaml").write_text(f"repos:\n  - {scan}\n")
    fallback = load_config()
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(tmp_path / "mistyped.yaml"))

    with pytest.raises(StoreError, match=r"LOOPCAPTAIN_CONFIG names .*mistyped\.yaml, which is not a file"):
        load_config()
    cli_main(["serve", "--port", str(free_port())])

    assert fallback.repos == (scan.resolve(),)
    assert "mistyped.yaml, which is not a file" in capsys.readouterr().out


def test_the_board_says_on_its_first_page_that_the_named_config_is_missing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from loopcaptain.board.app import create_app
    from loopcaptain.board.steer import Runner

    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(tmp_path / "mistyped.yaml"))
    app = create_app(runner=Runner(tmp_path / "state"), allowed_hosts=frozenset({"board.test"}))
    client = TestClient(app, base_url="http://board.test")
    client.cookies.set(app.state.session.cookie_name, app.state.session.issue() or "")

    page = client.get("/")

    assert page.status_code == 200 and "mistyped.yaml, which is not a file" in page.text


def test_watch_names_the_config_it_wrote(scan: Path, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["watch", str(scan)]) == 0

    out = capsys.readouterr().out
    assert str(home / ".config" / "loopcaptain" / "config.yaml") in out and "added" in out
    assert "warning" not in out


def test_watch_warns_when_the_board_started_here_reads_another_config(
    scan: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("loopcaptain.local.yaml").write_text("repos: []\n")

    assert cli_main(["watch", str(scan)]) == 0

    out = capsys.readouterr().out
    assert "warning: a board started in this folder reads" in out and "loopcaptain.local.yaml" in out


def test_watch_refuses_a_folder_that_does_not_exist_and_writes_nothing(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["watch", str(tmp_path / "nowhere")]) == 1

    assert "is not a folder; nothing was written" in capsys.readouterr().err
    assert not (home / ".config" / "loopcaptain" / "config.yaml").exists()


@pytest.mark.parametrize(
    ("flags", "words"), [([], "it has no `.loops/` folder"), (["--root"], "no sub-folder of it has")]
)
def test_watch_warns_about_a_folder_without_loops(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str], words: str
) -> None:
    (tmp_path / "empty").mkdir()

    assert cli_main(["watch", *flags, str(tmp_path / "empty")]) == 0

    out = capsys.readouterr().out
    assert "added" in out and f"warning: {words}" in out


def test_watch_with_root_finds_the_loops_one_level_down_and_does_not_warn(
    scan: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["watch", "--root", str(scan.parent)]) == 0

    assert "warning" not in capsys.readouterr().out


def test_the_demo_warns_when_the_board_started_here_would_not_show_it(
    scan: Path, home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli_main(["demo", "--target", str(tmp_path / "demo"), "--no-watch"])
    quiet = capsys.readouterr().out
    (home / ".config" / "loopcaptain").mkdir(parents=True)
    (home / ".config" / "loopcaptain" / "config.yaml").write_text(f"repos:\n  - {scan}\n")
    cli_main(["demo", "--target", str(tmp_path / "demo"), "--no-watch"])
    warned = capsys.readouterr().out

    assert "warning" not in quiet
    assert "which does not list" in warned and "loopcaptain watch" in warned


def test_the_empty_board_names_the_config_it_read(home: Path, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from loopcaptain.board.app import create_app
    from loopcaptain.board.steer import Runner

    (tmp_path / "empty").mkdir()
    Path("loopcaptain.local.yaml").write_text(f"repos:\n  - {tmp_path / 'empty'}\n")
    app = create_app(runner=Runner(tmp_path / "state"), allowed_hosts=frozenset({"board.test"}))
    client = TestClient(app, base_url="http://board.test")
    client.cookies.set(app.state.session.cookie_name, app.state.session.issue() or "")

    listed = client.get("/").text
    Path("loopcaptain.local.yaml").unlink()
    nothing = client.get("/").text

    assert "work/loopcaptain.local.yaml</code>" in listed and "none of the 1 folder it lists" in listed
    assert "found no <code>loopcaptain.local.yaml</code>" in nothing


def test_every_command_has_a_function_of_its_own_and_none_is_long() -> None:
    """One function per command: a new command adds a function, it does not lengthen one."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    lengths = {
        node.name: (node.end_lineno or node.lineno) - node.lineno + 1
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name != "build_parser"
    }
    choices = cli.build_parser()._subparsers._group_actions[0].choices  # type: ignore[union-attr]

    assert {name: length for name, length in lengths.items() if length > 50} == {}
    assert set(cli.COMMANDS) == set(choices or {})


@pytest.mark.parametrize(
    "command",
    [
        ["demo", "--no-watch", "--target", "{locked}/demo"],
        ["schema", "{locked}/schema"],
        ["emit", "scan", "round_started", "round=3", "--repo", "{locked}"],
        ["watch", "{folder}"],
    ],
)
def test_a_folder_that_cannot_be_written_is_one_line_not_a_traceback(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    locked, folder = tmp_path / "locked", tmp_path / "folder"
    (locked / ".loops" / "scan").mkdir(parents=True)
    (locked / ".loops" / "scan" / "loop.json").write_text('{"protocol": 1, "id": "scan"}')
    folder.mkdir()
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(locked / "config.yaml"))
    for path in (locked / ".loops" / "scan", locked):
        path.chmod(0o500)

    try:
        code = cli_main([part.format(locked=locked, folder=folder) for part in command])
    finally:
        for path in (locked, locked / ".loops" / "scan"):
            path.chmod(0o700)

    err = capsys.readouterr().err
    assert code == 1 and err.startswith("loopcaptain: ") and err.count("\n") == 1
    assert "Traceback" not in err and "ermission" in err


def test_watch_and_unwatch_keep_the_comments_and_the_other_lines_of_a_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, first, second = tmp_path / "config.yaml", tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    written = f"# what the board shows\nroots: []  # none yet\nrepos:\n    - {first}  # the scan\n\n# end\n"
    config.write_text(written)
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["watch", str(second)]) == 0 and cli_main(["watch", str(second), "--root"]) == 0
    added = config.read_text()
    assert cli_main(["unwatch", str(second)]) == 0

    assert added == (
        f"# what the board shows\nroots:  # none yet\n  - {second}\nrepos:\n    - {first}  # the scan\n"
        f"    - {second}\n\n# end\n"
    )
    assert config.read_text() == written.replace("roots: []  # none yet", "roots:  # none yet")
    assert parse_config(config) == Config(repos=(first.resolve(),), source=config)


def test_unwatch_finds_an_entry_by_the_folder_it_names_however_it_was_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, folder = tmp_path / "config.yaml", tmp_path / "work" / "tool"
    folder.mkdir(parents=True)
    config.write_text("repos:\n  - work/tool/   # relative to this file, with a slash\n  - work/other\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["watch", str(folder)]) == 0
    assert "already under repos" in capsys.readouterr().out
    assert cli_main(["unwatch", str(folder)]) == 0

    assert config.read_text() == "repos:\n  - work/other\n"
    assert "removed work/tool/ from repos" in capsys.readouterr().out


def test_a_list_written_on_one_line_is_still_edited_and_other_settings_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, first, second = tmp_path / "config.yaml", tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    config.write_text(f"repos: [{first}]\nlater: kept\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["watch", str(second)]) == 0

    assert parse_config(config).repos == (first.resolve(), second.resolve())
    assert "later: kept" in config.read_text()


def test_a_config_that_cannot_be_read_is_one_line_and_is_left_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("roots: [unclosed\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["watch", str(tmp_path)]) == 1 and cli_main(["unwatch", str(tmp_path)]) == 1

    err = capsys.readouterr().err
    assert err.count("loopcaptain: ") == 2 and "nothing was written" in err and "Traceback" not in err
    assert config.read_text() == "roots: [unclosed\n"


def test_a_config_is_written_beside_its_place_and_moved_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A write that fails half-way must leave the config a person wrote as it was."""
    config, folder = tmp_path / "config.yaml", tmp_path / "folder"
    folder.mkdir()
    config.write_text("# mine\nrepos: []\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    def fails(source: object, target: object) -> None:
        raise OSError(28, "No space left on device", str(target))

    monkeypatch.setattr("loopcaptain.board.discover.os.replace", fails)

    assert cli_main(["watch", str(folder)]) == 1
    assert config.read_text() == "# mine\nrepos: []\n" and "No space left" in capsys.readouterr().err


def test_hide_takes_one_loop_off_the_first_page_and_unhide_brings_it_back(
    scan: Path, helper: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop that died weeks ago stayed on the board for ever; only its whole repository could go."""
    helper.register("other", {"title": "Other loop"}, scan)
    config = tmp_path / "config.yaml"
    config.write_text(f"# mine\nrepos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    app = create_app(
        config=load_config, runner=Runner(tmp_path / "state"), allowed_hosts=frozenset({"b.test"})
    )
    client = TestClient(app, base_url="http://b.test")
    client.cookies.set(app.state.session.cookie_name, app.state.session.issue() or "")

    assert cli_main(["hide", str(scan), "scan"]) == 0
    hidden_now = client.get("/").text
    only_hidden = client.get("/?show=hidden").text
    page = client.get("/loop/some-repo/scan")
    assert cli_main(["unhide", str(scan), "scan"]) == 0

    assert config.read_text() == f"# mine\nrepos:\n  - {scan}\nhidden:\n"  # comments kept, the list emptied
    assert "Market scan" not in hidden_now and "Other loop" in hidden_now
    assert 'class="g-hidden">hidden<span class="n">1</span>' in hidden_now
    assert "Market scan" in only_hidden and "Other loop" not in only_hidden
    assert page.status_code == 200 and "Hidden from the first page" in page.text
    assert "Market scan" in client.get("/").text and parse_config(config).hidden == ()


def test_a_hidden_loop_leaves_the_figures_and_the_waiting_tab(
    scan: Path, helper: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper.emit("scan", "question", {"id": "seats", "text": "Per seat?"}, scan)
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    app = create_app(
        config=load_config, runner=Runner(tmp_path / "state"), allowed_hosts=frozenset({"b.test"})
    )
    client = TestClient(app, base_url="http://b.test")
    client.cookies.set(app.state.session.cookie_name, app.state.session.issue() or "")
    before = client.get("/?tab=waiting").text

    assert cli_main(["hide", str(scan), "scan"]) == 0
    after = client.get("/?tab=waiting").text

    assert "Per seat?" in before and "<title>(1) " in before
    assert "Per seat?" not in after and "<title>(1) " not in after


def test_hide_refuses_a_loop_that_is_not_there(
    scan: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["hide", str(scan), "ghost"]) == 1

    assert "no loop 'ghost'" in capsys.readouterr().err
    assert not (home / ".config" / "loopcaptain" / "config.yaml").exists()


def test_status_says_in_a_terminal_where_every_watched_loop_stands(
    scan: Path,
    helper: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """What waits was seen only on the board; a person in a terminal had to open a browser to know."""
    helper.register("asks", {"title": "Asks"}, scan)
    helper.emit("asks", "round_started", {"round": 1}, scan)
    helper.emit("asks", "question", {"id": "seats", "text": "Per seat\nor per team?"}, scan)
    helper.register("over", {"title": "Over"}, scan)
    helper.emit("over", "round_started", {"round": 1}, scan)
    helper.emit("over", "round_finished", {"round": 1, "verdict": "done"}, scan)
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\nhidden:\n  - {scan}/.loops/scan\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["status"]) == 0
    shown = capsys.readouterr().out.splitlines()
    assert cli_main(["status", "--all"]) == 0
    everything = capsys.readouterr().out

    assert len(shown) == 2 and shown[0].startswith("running     some-repo/asks  round 1")
    assert shown[0].endswith("asks: Per seat or per team?")
    assert shown[1] == "1 waiting for you, 2 hidden or finished not shown (--all)"
    assert "some-repo/scan" in everything and "done        some-repo/over" in everything


def test_status_prints_each_loop_as_a_json_line_for_a_script(
    scan: Path,
    helper: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The lines for a person could not be read by a script: a status bar or an agent had to parse columns."""
    helper.register("asks", {"title": "Asks"}, scan)
    helper.emit("asks", "round_started", {"round": 1}, scan)
    helper.emit("asks", "question", {"id": "seats", "text": "Per seat or per team?"}, scan)
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\nhidden:\n  - {scan}/.loops/scan\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["status", "--json"]) == 0
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert cli_main(["status", "--json", "--all"]) == 0
    everything = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    assert [row["loop"] for row in shown] == ["asks"]
    row = shown[0]
    assert row["status"] == "running" and row["repo"] == "some-repo" and row["round"] == 1
    assert row["title"] == "Asks" and row["question"] == "Per seat or per team?"
    assert row["path"] == str(scan / ".loops" / "asks") and row["last_event"].endswith("Z")
    assert {row["loop"]: row["hidden"] for row in everything} == {"asks": False, "scan": True}
    page = (Path(__file__).resolve().parents[1] / "docs" / "shell-loop.md").read_text(encoding="utf-8")
    table = page[page.index("## What `status --json` prints") :].split("\n## ", 1)[0]
    assert [name for name in row if f"| `{name}` |" not in table] == []  # a script reads the keys there


def test_status_watch_prints_again_until_it_is_interrupted(
    scan: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One print went stale at once: watching a loop in a terminal meant running the command again."""
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr("loopcaptain.cli.time.sleep", wait)

    assert cli_main(["status", "--watch", "2"]) == 0

    assert waits == [2.0, 2.0]
    assert capsys.readouterr().out.count("some-repo/scan") == 2


@pytest.mark.parametrize("seconds", ["-1", "0", "nan", "inf", "soon", "1e300", "86401"])
def test_status_watch_takes_only_a_number_of_seconds_above_zero_and_within_a_day(
    seconds: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--watch -1` and `--watch 1e300` ended in a traceback out of the wait, and `--watch 0` printed
    without a pause."""
    waits: list[float] = []

    def interrupted(wait: float) -> None:
        waits.append(wait)
        raise KeyboardInterrupt  # a wait that was not refused ends here, not in a print without end

    monkeypatch.setattr("loopcaptain.cli.time.sleep", interrupted)

    with pytest.raises(SystemExit) as refused:
        cli_main(["status", "--watch", seconds])

    printed = capsys.readouterr()
    assert refused.value.code == 2 and waits == [] and printed.out == ""
    assert f"--watch: {seconds!r} is not a number of seconds above 0 and at most 86400" in printed.err


def test_status_watch_takes_a_wait_of_a_whole_day(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    waits: list[float] = []

    def interrupted(seconds: float) -> None:
        waits.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr("loopcaptain.cli.time.sleep", interrupted)

    assert cli_main(["status", "--watch", "86400"]) == 0 and waits == [86400.0]


def test_the_help_of_status_json_says_which_loops_it_leaves_out(capsys: pytest.CaptureFixture[str]) -> None:
    """A script that read `status --json` got no line for a hidden or finished loop, and no word why."""
    with pytest.raises(SystemExit):
        cli_main(["status", "--help"])
    told = " ".join(capsys.readouterr().out.split())
    root = Path(__file__).resolve().parents[1]
    page = " ".join((root / "docs" / "shell-loop.md").read_text(encoding="utf-8").split())
    reference = (root / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")

    assert "hidden and finished loops are left out unless --all is given" in told
    assert "Without `--all`, hidden and finished loops are left out" in page
    assert "hidden and finished loops are left out unless --all is given" in reference


def test_inbox_prints_what_a_shell_loop_may_act_on_and_marks_it_read(
    scan: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A loop in shell could write events with `emit` and had no way to read what the person sent."""
    keys = signing.board_keys()
    store.append_inbox(scan, "scan", "reply", "Look at\nprices first.", keys=keys)
    store.append_inbox(scan, "scan", "stop", keys=keys)
    store.append_line(
        scan / ".loops" / "scan" / "inbox.jsonl", '{"id": "f1", "ts": "2026-11-15T00:00:00Z", "kind": "stop"}'
    )

    assert cli_main(["inbox", "scan", "--repo", str(scan)]) == 0
    first = capsys.readouterr()
    assert cli_main(["inbox", "scan", "--repo", str(scan)]) == 0
    second = capsys.readouterr()

    assert first.out == "reply\tLook at prices first.\nstop\t\n"
    assert "1 entry(ies) left out: not from the board, or stale" in first.err
    assert second.out == "" and second.err == ""


def test_inbox_as_json_shows_every_entry_with_what_was_checked(
    scan: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store.append_inbox(scan, "scan", "stop", keys=signing.board_keys())
    store.append_line(
        scan / ".loops" / "scan" / "inbox.jsonl", '{"id": "f1", "ts": "2026-11-15T00:00:00Z", "kind": "stop"}'
    )

    assert cli_main(["inbox", "scan", "--repo", str(scan), "--json"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    assert [(entry["kind"], entry["signed"], entry["stale"]) for entry in lines] == [
        ("stop", True, False),
        ("stop", False, False),
    ]
    assert cli_main(["inbox", "ghost", "--repo", str(scan)]) == 1


def test_helper_prints_the_helper_and_writes_it_where_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current = (Path(__file__).parent.parent / "standard" / "loops.py").read_text(encoding="utf-8")

    assert cli_main(["helper"]) == 0
    assert capsys.readouterr().out == current

    assert cli_main(["helper", "--write", str(tmp_path / "tools" / "loops.py")]) == 0
    assert (tmp_path / "tools" / "loops.py").read_text(encoding="utf-8") == current
    assert cli_main(["helper", "--write", str(tmp_path)]) == 0
    assert (tmp_path / "loops.py").read_text(encoding="utf-8") == current


def test_status_as_json_says_what_each_loop_works_toward(
    scan: Path,
    helper: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script that lists the loops had their status and no word on what each one is doing."""
    helper.register("priced", {"title": "Priced", "brief": {"goal": "Find the prices.\nBackground."}}, scan)
    helper.emit("priced", "round_started", {"round": 1}, scan)
    helper.emit(
        "priced", "round_finished", {"round": 1, "verdict": "continue", "next": "Ask two vendors."}, scan
    )
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))

    assert cli_main(["status", "--json"]) == 0
    rows = {row["loop"]: row for row in map(json.loads, capsys.readouterr().out.splitlines())}

    assert rows["priced"]["goal"] == "Find the prices." and rows["priced"]["next"] == "Ask two vendors."
    assert rows["scan"]["goal"] is None and rows["scan"]["next"] is None
