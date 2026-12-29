"""The far end: what a machine hands out of its own loops when another machine's sync asks."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from loopcaptain.cli import main
from loopcaptain.machines.far_end import VERSION, answer
from loopcaptain.protocol import store
from loopcaptain.protocol.signing import board_keys
from tests.conftest import name_files


@pytest.fixture
def watched(scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The `scan` repository, watched by this machine's own config, with a state folder of its own."""
    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "state"))
    return scan


def pull(have: dict[str, Any] | None = None) -> dict[str, Any]:
    return answer({"version": VERSION, "do": "pull", "have": have or {}})


def only_loop(reply: dict[str, Any]) -> dict[str, Any]:
    (repo,) = reply["repos"]
    (loop,) = repo["loops"]
    return dict(loop)


def log_of(repo: Path) -> Path:
    return repo / ".loops" / "scan" / "events.jsonl"


def test_a_first_pull_hands_out_the_three_files_of_a_watched_loop(watched: Path) -> None:
    reply = pull()

    assert reply["ok"] is True and reply["version"] == VERSION
    assert [repo["key"] for repo in reply["repos"]] == ["some-repo"]
    loop = only_loop(reply)
    assert loop["id"] == "scan"
    assert json.loads(loop["manifest"])["title"] == "Market scan"
    assert loop["events"] == {"from": 0, "text": log_of(watched).read_text(encoding="utf-8"), "more": False}
    assert loop["inbox"] == ""


def test_a_repository_this_machine_does_not_watch_is_not_handed_out(
    watched: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty.yaml"
    empty.write_text("repos: []\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(empty))

    assert pull()["repos"] == []


def have_of(text: str) -> dict[str, Any]:
    data = text.encode("utf-8")
    return {"some-repo": {"scan": {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}}}


def test_a_later_pull_sends_only_what_the_log_gained(watched: Path) -> None:
    before = log_of(watched).read_text(encoding="utf-8")
    with log_of(watched).open("a", encoding="utf-8") as log:
        log.write('{"ts": "2026-01-01T00:00:00Z", "event": "note", "text": "one more"}\n')

    events = only_loop(pull(have_of(before)))["events"]

    gained = log_of(watched).read_text()[len(before) :]
    assert events == {"from": len(before.encode("utf-8")), "text": gained, "more": False}


def test_a_log_that_was_written_anew_is_sent_whole(watched: Path) -> None:
    before = log_of(watched).read_text(encoding="utf-8")
    log_of(watched).write_text(before.replace("First pass.", "Another pass"), encoding="utf-8")

    events = only_loop(pull(have_of(before)))["events"]

    assert events == {"from": 0, "text": log_of(watched).read_text(encoding="utf-8"), "more": False}


def test_a_last_line_still_being_written_is_not_sent(watched: Path) -> None:
    whole = log_of(watched).read_text(encoding="utf-8")
    with log_of(watched).open("a", encoding="utf-8") as log:
        log.write('{"ts": "2026-01-01T00:00:00Z", "event": "no')

    assert only_loop(pull())["events"]["text"] == whole


def test_a_line_this_machines_board_did_not_sign_is_named_untrusted(watched: Path) -> None:
    signed = store.append_inbox(watched, "scan", "reply", "from the board", keys=board_keys())
    forged = {"id": "20260101T000000-aaaa", "ts": "2026-01-01T00:00:00Z", "kind": "stop", "loop": "scan"}
    with (watched / ".loops" / "scan" / "inbox.jsonl").open("a", encoding="utf-8") as inbox:
        inbox.write(json.dumps(forged) + "\n")

    loop = only_loop(pull())

    assert loop["untrusted"] == [forged["id"]]
    assert signed.id in loop["inbox"] and forged["id"] in loop["inbox"]


def test_without_a_board_secret_nothing_can_be_told_apart(watched: Path) -> None:
    assert only_loop(pull())["untrusted"] is None


def test_a_loop_this_machine_never_started_has_no_process(watched: Path) -> None:
    assert only_loop(pull())["process"] is None


def test_a_loop_whose_files_cannot_be_read_is_named_and_the_rest_is_sent(watched: Path) -> None:
    other = watched / ".loops" / "other"
    other.mkdir()
    (other / "loop.json").write_text((watched / ".loops" / "scan" / "loop.json").read_text())
    (other / "events.jsonl").mkdir()  # no file: the log cannot be read

    loops = {loop["id"]: loop for loop in pull()["repos"][0]["loops"]}

    assert "not a regular file" in loops["other"]["error"]
    assert "manifest" in loops["scan"]


@pytest.mark.parametrize(
    ("request_", "said"),
    [
        ("no object", "one JSON object"),
        ({"version": VERSION + 1, "do": "pull"}, "speaks version"),
        ({"version": VERSION, "do": "dance"}, "dance"),
        ({"version": VERSION, "do": "pull", "have": []}, "have"),
    ],
)
def test_a_request_that_cannot_be_answered_is_refused_in_words(request_: object, said: str) -> None:
    reply = answer(request_)

    assert reply["ok"] is False and said in reply["error"]


def test_the_command_reads_one_request_and_writes_one_reply(
    watched: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"version": VERSION, "do": "pull"})))

    assert main(["far-end"]) == 0

    assert only_loop(json.loads(capsys.readouterr().out))["id"] == "scan"


def test_the_command_answers_what_is_no_json_with_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))

    assert main(["far-end"]) == 1

    assert json.loads(capsys.readouterr().out)["ok"] is False


# ---- what the person sent from another machine's board ----


def a_reply(ident: str = "20260101T000000-ab12", **fields: object) -> dict[str, Any]:
    entry = {"id": ident, "ts": "2026-01-01T00:00:00.000Z", "kind": "reply", "text": "Go on.", "loop": "scan"}
    return {**entry, **fields}


def deliver(*entries: object, key: str = "some-repo", loop: str = "scan") -> dict[str, Any]:
    return answer({"version": VERSION, "do": "deliver", "key": key, "loop": loop, "entries": list(entries)})


def test_a_delivered_line_is_signed_here_so_the_loop_reads_it_as_the_boards(watched: Path) -> None:
    reply = deliver(a_reply(loop_sig="made-on-the-other-machine", sig="also"))

    assert reply["ok"] is True and reply["held"] == ["20260101T000000-ab12"] and reply["refused"] == []
    (taken,) = store.taken(watched, "scan")
    assert (taken["text"], taken["signed"]) == ("Go on.", True)


def test_a_line_delivered_twice_is_in_the_inbox_once(watched: Path) -> None:
    deliver(a_reply())

    again = deliver(a_reply())

    assert again["held"] == ["20260101T000000-ab12"]
    assert len(store.read_inbox(watched, "scan")[0]) == 1


def test_nothing_is_delivered_to_a_loop_this_machine_does_not_watch(watched: Path) -> None:
    reply = deliver(a_reply(), key="another-repo")

    assert reply["ok"] is False and "watches no loop" in reply["error"]
    assert store.read_inbox(watched, "scan")[0] == []


@pytest.mark.parametrize(
    ("entry", "said"),
    [
        (a_reply(kind="dance"), "not an inbox line"),
        (a_reply(loop="other"), "another loop"),
        (a_reply(loop=None), "another loop"),
        ("no object", "not an inbox line"),
    ],
)
def test_a_line_that_is_none_for_this_loop_is_refused_and_the_rest_delivered(
    watched: Path, entry: object, said: str
) -> None:
    reply = deliver(entry, a_reply("20260101T000001-cd34"))

    assert reply["held"] == ["20260101T000001-cd34"]
    assert said in reply["refused"][0]["error"]


def test_deliver_without_a_list_of_entries_is_refused(watched: Path) -> None:
    reply = answer({"version": VERSION, "do": "deliver", "key": "some-repo", "loop": "scan"})

    assert reply["ok"] is False and "entries" in reply["error"]


# ---- starting and ending a loop for another machine's board ----

SLEEP = f"{sys.executable} -c 'import time; time.sleep(60)'"


def declare_start(repo: Path, command: str) -> None:
    manifest = repo / ".loops" / "scan" / "loop.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "commands": {"start": command}}), encoding="utf-8")


def ask(do: str, command: str = "", key: str = "some-repo") -> dict[str, Any]:
    return answer({"version": VERSION, "do": do, "key": key, "loop": "scan", "command": command})


@pytest.fixture
def sleeper(watched: Path) -> Iterator[Path]:
    """A loop whose start command sleeps; whatever a test started is ended after it."""
    declare_start(watched, SLEEP)
    yield watched
    ask("end")


def test_start_runs_the_declared_command_on_this_machine(sleeper: Path) -> None:
    reply = ask("start", SLEEP)

    assert reply["ok"] is True and "started" in reply["said"] and f"pid {reply['pid']}" in reply["said"]
    process = only_loop(pull())["process"]
    assert (process["pid"], process["alive"], process["command"]) == (reply["pid"], True, SLEEP)


def test_a_command_other_than_the_declared_one_is_not_started(sleeper: Path) -> None:
    reply = ask("start", f"{sys.executable} -c pass")

    assert reply["ok"] is False and "changed" in reply["error"]
    assert only_loop(pull())["process"] is None


def test_a_loop_that_runs_is_not_started_a_second_time(sleeper: Path) -> None:
    ask("start", SLEEP)

    again = ask("start", SLEEP)

    assert again["ok"] is False and "already running" in again["error"]


def test_end_signals_the_process_this_machine_started(sleeper: Path) -> None:
    ask("start", SLEEP)

    reply = ask("end")

    assert reply["ok"] is True and "told to end" in reply["said"]
    assert ask("end")["ok"] is False


def test_nothing_is_started_for_a_loop_this_machine_does_not_watch(sleeper: Path) -> None:
    reply = ask("start", SLEEP, key="another-repo")

    assert reply["ok"] is False and "watches no loop" in reply["error"]


# ---- the files a loop names ----


def test_a_text_file_a_loop_names_is_handed_out(watched: Path) -> None:
    (watched / "notes").mkdir()
    (watched / "notes" / "plan.md").write_text("# The plan\n", encoding="utf-8")
    name_files(watched, "notes/plan.md")

    files = only_loop(pull())["files"]

    assert files == {"names": ["notes/plan.md"], "texts": {"notes/plan.md": "# The plan\n"}}


def test_a_file_the_asking_machine_holds_is_named_and_not_sent_again(watched: Path) -> None:
    (watched / "plan.md").write_text("# The plan\n", encoding="utf-8")
    name_files(watched, "plan.md")
    digest = hashlib.sha256(b"# The plan\n").hexdigest()
    request = {"version": VERSION, "do": "pull", "have_files": {"some-repo": {"plan.md": digest}}}

    files = only_loop(answer(request))["files"]

    assert files == {"names": ["plan.md"], "texts": {}}


def test_only_what_this_machines_board_would_show_is_handed_out(watched: Path, tmp_path: Path) -> None:
    (tmp_path / "outside.md").write_text("not of the repository", encoding="utf-8")
    for name in (".env", "id_rsa.txt", "picture.png", "big.md", "binary.md"):
        (watched / name).write_text("x", encoding="utf-8")
    (watched / "big.md").write_text("x" * 3_000_000, encoding="utf-8")
    (watched / "binary.md").write_bytes(b"\xff\xfe\x00")
    name_files(
        watched,
        ".env",
        "id_rsa.txt",
        "picture.png",
        "big.md",
        "binary.md",
        "../outside.md",
        ".loops/scan/inbox.jsonl",
        "no-such-file.md",
    )

    assert only_loop(pull())["files"] == {"names": [], "texts": {}}
