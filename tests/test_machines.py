"""Other machines: how they are named, and how one turn of the sync copies what a machine hands out."""

from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from loopcaptain.board.copies import folder_of, heard_of, requests_of
from loopcaptain.board.discover import Repo, find_repos, load_config, named_machines
from loopcaptain.board.steer import ask_there, waiting_there
from loopcaptain.cli import main
from loopcaptain.machines import far_end, sync
from loopcaptain.machines.far_end import VERSION
from loopcaptain.machines.names import edit_machines
from loopcaptain.machines.sync import run_far, ssh_argv, turn
from loopcaptain.protocol import store
from loopcaptain.protocol.models import now
from loopcaptain.protocol.signing import board_keys
from loopcaptain.protocol.store import StoreError
from tests.conftest import Far, name_files

Ask = Callable[[str, dict[str, Any]], dict[str, Any]]


def copy_of(loop: str = "scan", repo: str = "some-repo") -> Path:
    return folder_of("far") / "repos" / repo / ".loops" / loop


def there(scan: Path, name: str) -> Path:
    return scan / ".loops" / "scan" / name


# ---- naming a machine ----


def test_the_machines_are_the_names_in_the_persons_own_config(near: Path) -> None:
    assert named_machines() == ("far",)


def test_a_config_beside_the_working_folder_names_no_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "loopcaptain.local.yaml").write_text("machines:\n  - shipped\n", encoding="utf-8")

    assert named_machines() == ()


def test_a_name_in_the_config_that_is_not_plain_is_passed_over(near: Path) -> None:
    near.write_text("machines:\n  - -oProxyCommand=x\n  - far\n  - 7\n", encoding="utf-8")

    assert named_machines() == ("far",)


def test_adding_a_machine_keeps_the_configs_comments(near: Path) -> None:
    said = edit_machines(add="deploy@build-box")

    assert near.read_text(encoding="utf-8") == (
        "# the board of this machine\nmachines:\n  - far\n  - deploy@build-box\n"
    )
    assert said == [f"{near}: added deploy@build-box to machines"]
    assert edit_machines(add="far") == ["far is already under machines"]


@pytest.mark.parametrize("name", ["-oProxyCommand=x", "two words", "a;b", "", "a/b", "x" * 300, "@host"])
def test_a_name_that_is_not_plain_is_refused_and_nothing_is_written(near: Path, name: str) -> None:
    before = near.read_text(encoding="utf-8")

    with pytest.raises(StoreError, match="not a name"):
        edit_machines(add=name)

    assert near.read_text(encoding="utf-8") == before


def test_removing_a_machine_takes_it_out_and_keeps_its_copy_unless_told(near: Path, far: Far) -> None:
    turn("far", far.ask)

    assert edit_machines(remove="far") == [f"{near}: removed far from machines"]
    assert named_machines() == () and copy_of().is_dir()
    assert edit_machines(remove="far") == [f"far is not in {near}"]


def test_the_command_adds_lists_and_forgets(near: Path, far: Far, capsys: pytest.CaptureFixture[str]) -> None:
    turn("far", far.ask)

    assert main(["machines", "add", "build-box"]) == 0
    assert main(["machines"]) == 0
    listed = capsys.readouterr().out
    assert "far: 1 loop, heard" in listed and "build-box: never heard from" in listed
    assert main(["machines", "remove", "far", "--forget"]) == 0
    assert not folder_of("far").exists()


# ---- one turn ----


def test_a_turn_copies_each_loop_of_the_machine(scan: Path, far: Far) -> None:
    heard = turn("far", far.ask)

    for name in ("loop.json", "events.jsonl"):
        assert (copy_of() / name).read_bytes() == there(scan, name).read_bytes()
    assert heard.error == "" and heard.loops == 1
    kept = heard_of("far")
    assert kept.error == "" and kept.heard is not None
    assert kept.loop("some-repo", "scan")["path"] == str(scan)


def test_a_later_turn_asks_only_for_what_the_log_gained(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    with there(scan, "events.jsonl").open("a", encoding="utf-8") as log:
        log.write('{"ts": "2026-01-01T00:00:00Z", "event": "round_started", "round": 3}\n')
    replies = []

    def recorded(name: str, request: dict[str, Any]) -> dict[str, Any]:
        replies.append(far.ask(name, request))
        return replies[-1]

    turn("far", recorded)

    assert replies[0]["repos"][0]["loops"][0]["events"]["from"] > 0
    assert (copy_of() / "events.jsonl").read_bytes() == there(scan, "events.jsonl").read_bytes()


def test_a_log_written_anew_on_the_machine_replaces_the_copy(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    log = there(scan, "events.jsonl")
    log.write_text(log.read_text(encoding="utf-8").replace("First pass.", "Another."), encoding="utf-8")

    turn("far", far.ask)

    assert (copy_of() / "events.jsonl").read_bytes() == log.read_bytes()


def test_a_loop_that_is_gone_on_the_machine_leaves_the_copy(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    there(scan, "loop.json").unlink()

    turn("far", far.ask)

    assert not (folder_of("far") / "repos" / "some-repo").exists()


def test_a_machine_that_does_not_answer_keeps_its_copy_and_says_why(scan: Path, far: Far) -> None:
    first = turn("far", far.ask).heard

    def silent(name: str, request: dict[str, Any]) -> dict[str, Any]:
        raise StoreError("did not answer within 60 seconds")

    heard = turn("far", silent)

    assert heard.error == "did not answer within 60 seconds" and heard.heard == first
    assert heard_of("far").error == heard.error and copy_of().is_dir()


def test_a_refusal_of_the_machine_is_kept_as_the_reason(near: Path) -> None:
    heard = turn("far", lambda name, request: {"ok": False, "error": "speaks version 2"})

    assert heard.error == "speaks version 2" and heard.heard is None


def hostile(key: object = "some-repo", loop: object = "scan", **fields: object) -> Ask:
    entry = {"id": loop, "path": "/x", "manifest": "{}", "events": {"from": 0, "text": ""}, "inbox": ""}
    reply = {"ok": True, "version": VERSION, "repos": [{"key": key, "loops": [{**entry, **fields}]}]}
    return lambda name, request: reply


@pytest.mark.parametrize(
    "reply",
    [
        hostile(key=".."),
        hostile(key="../../outside"),
        hostile(key="/absolute"),
        hostile(key="a/b"),
        hostile(key=""),
        hostile(key=7),
        hostile(loop="../up"),
        hostile(loop="Not-A-Slug"),
        hostile(loop=None),
        hostile(manifest=7),
        hostile(events="text"),
        hostile(events={"from": "0", "text": ""}),
        hostile(events={"from": 5, "text": "x\n"}),
        hostile(inbox=None),
    ],
)
def test_a_reply_that_names_a_place_outside_the_copy_writes_nothing(near: Path, reply: Ask) -> None:
    heard = turn("far", reply)

    root = folder_of("far")
    written = sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())
    assert written == ["machine.json"] and heard.left_out
    assert not [path for path in near.parent.rglob("loop.json") if root not in path.parents]


def test_a_reply_that_is_no_list_of_repositories_is_an_error(near: Path) -> None:
    heard = turn("far", lambda name, request: {"ok": True, "repos": "none"})

    assert "cannot be read" in heard.error


# ---- what the person sent ----


def answered_here(text: str = "Yes, go on.") -> str:
    """An answer as this machine's board writes it: into the copy, signed with this machine's key."""
    return store.append_inbox(copy_of().parents[1], "scan", "reply", text, keys=board_keys()).id


def inbox_there(far: Far, scan: Path) -> list[dict[str, Any]]:
    with far.there():
        return store.checked(scan, "scan", store.read_inbox(scan, "scan")[0])


def test_an_answer_reaches_the_loops_inbox_on_its_machine_once_and_signed_there(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    sent = answered_here()

    turn("far", far.ask)
    turn("far", far.ask)

    (line,) = inbox_there(far, scan)
    assert (line["id"], line["text"], line["signed"]) == (sent, "Yes, go on.", True)
    assert heard_of("far").loop("some-repo", "scan")["held"] == [sent]
    assert len(store.read_inbox(copy_of().parents[1], "scan")[0]) == 1


def test_an_answer_given_while_the_machine_is_away_arrives_when_it_answers_again(
    scan: Path, far: Far
) -> None:
    turn("far", far.ask)
    sent = answered_here()

    def away(name: str, request: dict[str, Any]) -> dict[str, Any]:
        raise StoreError("Connection refused")

    turn("far", away)
    assert inbox_there(far, scan) == [] and sent not in heard_of("far").loop("some-repo", "scan").get(
        "held", []
    )

    turn("far", far.ask)

    assert [line["id"] for line in inbox_there(far, scan)] == [sent]


def test_a_line_written_on_the_machine_comes_into_the_copy_once(scan: Path, far: Far) -> None:
    with far.there():
        there = store.append_inbox(scan, "scan", "stop", keys=board_keys()).id

    turn("far", far.ask)
    turn("far", far.ask)

    assert [entry.id for entry in store.read_inbox(copy_of().parents[1], "scan")[0]] == [there]


def test_a_delivery_that_fails_is_named_and_tried_again(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    sent = answered_here()

    def no_delivery(name: str, request: dict[str, Any]) -> dict[str, Any]:
        if request["do"] == "deliver":
            raise StoreError("the line broke")
        return far.ask(name, request)

    heard = turn("far", no_delivery)

    assert "the line broke" in heard.error and heard.heard is not None
    assert sent not in heard.loop("some-repo", "scan")["held"]
    assert turn("far", far.ask).error == "" and [line["id"] for line in inbox_there(far, scan)] == [sent]


# ---- the files a loop names ----


def test_a_file_a_loop_names_is_copied_and_taken_out_when_it_is_gone(scan: Path, far: Far) -> None:
    (scan / "notes").mkdir()
    (scan / "notes" / "plan.md").write_text("# The plan\n", encoding="utf-8")
    name_files(scan, "notes/plan.md")
    copied = copy_of().parents[1] / "notes" / "plan.md"

    turn("far", far.ask)
    assert copied.read_text(encoding="utf-8") == "# The plan\n"
    turn("far", far.ask)
    assert copied.read_text(encoding="utf-8") == "# The plan\n"

    (scan / "notes" / "plan.md").unlink()
    turn("far", far.ask)

    assert not copied.exists() and not copied.parent.exists() and copy_of().is_dir()


@pytest.mark.parametrize(
    "path",
    [
        "../../../outside.md",
        "/absolute.md",
        ".loops/planted/loop.json",
        ".env",
        "tool.bin",
        "a/../../b.md",
        "",
    ],
)
def test_a_file_name_from_a_machine_that_would_leave_the_copy_is_not_written(near: Path, path: str) -> None:
    files = {"names": [path], "texts": {path: "planted"}}

    turn("far", hostile(manifest='{"protocol": 1}', files=files))

    root = folder_of("far")
    written = sorted(str(found.relative_to(root)) for found in root.rglob("*") if found.is_file())
    loop = "repos/some-repo/.loops/scan"
    assert written == ["machine.json", f"{loop}/events.jsonl", f"{loop}/loop.json"]
    assert not [
        found for found in near.parent.rglob("*") if found.is_file() and found.read_bytes() == b"planted"
    ]


# ---- start and end ----

SLEEP = f"{sys.executable} -c 'import time; time.sleep(60)'"


@pytest.fixture
def sleeper(scan: Path, far: Far) -> Iterator[Repo]:
    """The copy of a loop whose start command sleeps; what a test started there is ended after it."""
    manifest = there(scan, "loop.json")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "commands": {"start": SLEEP}}), encoding="utf-8")
    turn("far", far.ask)
    (repo,) = find_repos(load_config())
    yield repo
    far.ask("far", {"version": VERSION, "do": "end", "key": "some-repo", "loop": "scan"})


def away(name: str, request: dict[str, Any]) -> dict[str, Any]:
    raise StoreError("Connection refused")


def test_a_start_asked_on_this_machine_runs_on_the_loops_machine(sleeper: Repo, far: Far) -> None:
    ask_there(sleeper, "scan", "start", SLEEP)
    assert waiting_there(sleeper, "scan") == "start"

    heard = turn("far", far.ask)

    told = heard.loop("some-repo", "scan")
    assert told["process"]["alive"] is True and told["last"]["ok"] is True
    assert told["last"]["do"] == "start" and "started" in told["last"]["text"]
    assert waiting_there(sleeper, "scan") == ""


def test_an_end_asked_on_this_machine_ends_the_process_there(sleeper: Repo, far: Far) -> None:
    ask_there(sleeper, "scan", "start", SLEEP)
    turn("far", far.ask)
    ask_there(sleeper, "scan", "end")

    told = turn("far", far.ask).loop("some-repo", "scan")

    assert (told["last"]["do"], told["last"]["ok"]) == ("end", True)


def test_a_refusal_of_the_machine_is_kept_for_the_page(sleeper: Repo, far: Far) -> None:
    ask_there(sleeper, "scan", "start", "another command")

    told = turn("far", far.ask).loop("some-repo", "scan")

    assert told["last"]["ok"] is False and "changed" in told["last"]["text"] and told["process"] is None


def test_a_start_the_machine_did_not_answer_is_not_sent_a_second_time(sleeper: Repo, far: Far) -> None:
    """The machine may have started the command although its answer was lost: asking again would
    run it again."""
    ask_there(sleeper, "scan", "start", SLEEP)

    told = turn("far", away).loop("some-repo", "scan")

    assert waiting_there(sleeper, "scan") == ""
    assert told["last"]["ok"] is False and "press Start again" in told["last"]["text"]
    assert turn("far", far.ask).loop("some-repo", "scan")["process"] is None


def test_a_start_that_waited_two_minutes_is_dropped_and_said_so(sleeper: Repo, far: Far) -> None:
    ask_there(sleeper, "scan", "start", SLEEP)
    (request,) = requests_of("far").glob("*.json")
    old = {
        **json.loads(request.read_text(encoding="utf-8")),
        "asked": (now() - timedelta(minutes=3)).isoformat(),
    }
    request.write_text(json.dumps(old), encoding="utf-8")

    told = turn("far", far.ask).loop("some-repo", "scan")

    assert told["last"]["ok"] is False and "nothing was sent" in told["last"]["text"]
    assert told["process"] is None and waiting_there(sleeper, "scan") == ""


def test_a_request_file_that_cannot_be_read_is_dropped(sleeper: Repo, far: Far) -> None:
    (requests_of("far")).mkdir(parents=True, exist_ok=True)
    (requests_of("far") / "broken.json").write_text("{not json", encoding="utf-8")

    turn("far", far.ask)

    assert not list(requests_of("far").glob("*.json"))


# ---- a machine that sends what cannot be kept ----


@pytest.mark.parametrize(
    "reply",
    [
        hostile(manifest="a lone surrogate \ud800"),
        hostile(key="k" * 300),
        hostile(files={"names": ["a.md", "a.md/b.md"], "texts": {"a.md": "x", "a.md/b.md": "y"}}),
        hostile(files={"names": ["a\0.md"], "texts": {"a\0.md": "x"}}),
        hostile(files={"names": [".LOOPS/scan/loop.json"], "texts": {".LOOPS/scan/loop.json": "planted"}}),
        lambda name, request: {"ok": False, "error": "a lone surrogate \ud800"},
        lambda name, request: {
            "ok": True,
            "repos": [{"key": "some-repo", "loops": [{"id": "scan", "error": 7}]}],
        },
    ],
)
def test_no_reply_of_a_machine_makes_a_turn_raise(near: Path, reply: Ask) -> None:
    heard = turn("far", reply)

    assert heard_of("far") == heard
    assert not [
        path for path in folder_of("far").rglob("*") if path.is_file() and b"planted" in path.read_bytes()
    ]


def test_an_answer_not_delivered_yet_outlives_a_turn_that_lists_no_loop(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    sent = answered_here()

    turn("far", lambda name, request: {"ok": True, "repos": []})
    turn("far", far.ask)

    assert [line["id"] for line in inbox_there(far, scan)] == [sent]


def test_a_loop_whose_reply_cannot_be_copied_keeps_its_copy(scan: Path, far: Far) -> None:
    turn("far", far.ask)

    turn("far", hostile(events="no object"))

    assert copy_of().is_dir()


def test_a_log_longer_than_one_reply_carries_arrives_over_several_turns(
    scan: Path, far: Far, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(far_end, "LOG_BYTES_A_TURN", 400)
    whole = there(scan, "events.jsonl").read_bytes()
    assert len(whole) > 900

    sizes = []
    for _ in range(6):
        turn("far", far.ask)
        sizes.append((copy_of() / "events.jsonl").stat().st_size)

    assert sizes[0] < len(whole) and sizes[-1] == len(whole) and sizes == sorted(sizes)
    assert (copy_of() / "events.jsonl").read_bytes() == whole


def test_the_sync_goes_on_when_one_machines_turn_raises(
    near: Path, far: Far, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    near.write_text("machines:\n  - broken\n  - far\n", encoding="utf-8")

    asked = threading.Event()

    def ask(name: str, request: dict[str, Any]) -> dict[str, Any]:
        if name == "broken":
            asked.set()
            raise RuntimeError("nobody foresaw this")
        asked.wait(10)  # the stand-in machine swaps this process's environment while it answers
        return far.ask(name, request)

    monkeypatch.setattr(sync, "over_ssh", ask)

    assert main(["machines", "sync", "--once"]) == 0

    said = capsys.readouterr()
    assert "far: 1 loop" in said.out and "broken" in said.err and "nobody foresaw this" in said.err


# ---- over ssh ----


def test_the_command_line_for_a_machine_holds_its_name_and_nothing_else_of_it() -> None:
    assert ssh_argv("deploy@build-box") == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "--",
        "deploy@build-box",
        sync.FAR_COMMAND,
    ]


def stand_in(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_the_reply_of_the_far_program_is_read_and_the_request_is_its_input() -> None:
    echo = "import sys, json; print(json.dumps({'ok': True, 'got': json.load(sys.stdin)}))"

    assert run_far(stand_in(echo), {"do": "pull", "text": "it's; $(x)"}) == {
        "ok": True,
        "got": {"do": "pull", "text": "it's; $(x)"},
    }


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("import time; time.sleep(30)", "did not answer within"),
        ("print('x' * 5000)", "more than"),
        (
            "import sys; sys.stderr.write('Permission denied (publickey).\\n'); sys.exit(255)",
            "Permission denied",
        ),
        ("import sys; sys.exit(127)", "is not installed there"),
        ("print('no json')", "no reply"),
        ("print('[1]')", "no reply"),
    ],
)
def test_a_far_program_that_fails_is_an_error_in_words(code: str, said: str) -> None:
    with pytest.raises(StoreError, match=said):
        run_far(stand_in(code), {}, timeout=1.0, limit=1000)


def test_a_program_that_is_not_there_is_an_error_in_words() -> None:
    with pytest.raises(StoreError, match="cannot run"):
        run_far(["no-such-program-on-this-machine"], {})


def test_a_refusal_with_exit_code_1_is_still_the_reply() -> None:
    code = 'import sys; print(\'{"ok": false, "error": "no"}\'); sys.exit(1)'

    assert run_far(stand_in(code), {}) == {"ok": False, "error": "no"}


# ---- the command ----


def test_one_machine_that_fails_does_not_stop_the_others(
    near: Path, far: Far, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    near.write_text("machines:\n  - broken\n  - far\n", encoding="utf-8")

    asked = threading.Event()

    def ask(name: str, request: dict[str, Any]) -> dict[str, Any]:
        if name == "broken":
            asked.set()
            raise StoreError("Connection refused")
        asked.wait(10)  # the stand-in machine swaps this process's environment while it answers
        return far.ask(name, request)

    monkeypatch.setattr(sync, "over_ssh", ask)

    assert main(["machines", "sync", "--once"]) == 0

    said = capsys.readouterr().out
    assert "broken: not heard from: Connection refused" in said and "far: 1 loop" in said
    assert copy_of().is_dir()


def test_sync_without_a_named_machine_says_how_to_name_one(
    near: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    near.write_text("repos: []\n", encoding="utf-8")

    assert main(["machines", "sync", "--once"]) == 1
    assert "loopcaptain machines add" in capsys.readouterr().err


def test_a_loop_its_machine_cannot_read_is_named_with_the_reason(
    scan: Path, far: Far, capsys: pytest.CaptureFixture[str]
) -> None:
    turn("far", far.ask)
    there(scan, "loop.json").write_text("{ not json", encoding="utf-8")

    heard = turn("far", far.ask)

    assert len(heard.left_out) == 1 and heard.left_out[0].startswith("some-repo/scan: ")
    assert copy_of().is_dir()
    assert main(["machines"]) == 0
    assert heard.left_out[0] in capsys.readouterr().out


def test_a_log_the_reply_has_no_room_for_is_not_sent_as_an_empty_one() -> None:
    assert far_end.tail('{"a": 1}\n', None, [0]) == {"from": 0, "text": "", "more": True}


def test_a_reply_that_held_the_log_back_leaves_the_copy_as_it_was(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    held = (copy_of() / "events.jsonl").read_bytes()
    manifest = there(scan, "loop.json").read_text(encoding="utf-8")

    turn("far", hostile(manifest=manifest, events={"from": 0, "text": "", "more": True}))

    assert held and (copy_of() / "events.jsonl").read_bytes() == held


def test_the_files_of_all_loops_share_what_one_reply_carries(
    scan: Path, far: Far, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-repo"
    other.mkdir()
    for repo in (scan, other):
        (repo / "notes.md").write_text("n" * 600, encoding="utf-8")
    shutil.copytree(scan / ".loops", other / ".loops")
    name_files(scan, "notes.md")
    name_files(other, "notes.md")
    far.config.write_text(f"repos:\n  - {scan}\n  - {other}\n", encoding="utf-8")
    monkeypatch.setattr(far_end, "MAX_FILES_BYTES", 1000)

    turn("far", far.ask)
    first = [
        (copy_of(repo=name).parent.parent / "notes.md").is_file() for name in ("some-repo", "other-repo")
    ]
    turn("far", far.ask)
    second = [
        (copy_of(repo=name).parent.parent / "notes.md").is_file() for name in ("some-repo", "other-repo")
    ]

    assert sorted(first) == [False, True] and second == [True, True]


def test_a_start_nothing_carried_for_two_minutes_is_no_longer_on_its_way(far: Far) -> None:
    turn("far", far.ask)
    repo = next(repo for repo in find_repos(load_config()) if repo.machine == "far")
    ask_there(repo, "scan", "start", command="echo")
    assert waiting_there(repo, "scan") == "start"

    (request,) = requests_of("far").glob("*.json")
    kept = json.loads(request.read_text(encoding="utf-8"))
    kept["asked"] = (now() - timedelta(minutes=3)).isoformat()
    request.write_text(json.dumps(kept), encoding="utf-8")

    assert waiting_there(repo, "scan") == ""


def test_the_machines_are_asked_side_by_side(
    near: Path, far: Far, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    near.write_text("machines:\n  - hangs\n  - far\n", encoding="utf-8")
    asked, answered = threading.Event(), threading.Event()
    waited: list[bool] = []

    def ask(name: str, request: dict[str, Any]) -> dict[str, Any]:
        if name == "hangs":
            asked.set()
            waited.append(answered.wait(10))
            raise StoreError("no answer in time")
        asked.wait(10)  # the stand-in machine swaps this process's environment while it answers
        reply = far.ask(name, request)
        answered.set()
        return reply

    monkeypatch.setattr(sync, "over_ssh", ask)

    assert main(["machines", "sync", "--once"]) == 0

    assert waited == [True]
    assert "far: 1 loop" in capsys.readouterr().out


# ---- what a second look found ----


def test_the_far_command_runs_with_the_path_of_a_login_shell(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".profile").write_text('echo "a greeting"\nexport PATH="$HOME/tools:$PATH"\n', encoding="utf-8")
    command = home / ".local" / "bin" / "loopcaptain"
    command.write_text('#!/bin/sh\nprintf "%s|%s|" "$1" "$PATH"\ncat\n', encoding="utf-8")
    command.chmod(0o755)
    env = {"HOME": str(home), "SHELL": "/bin/sh", "PATH": "/usr/bin:/bin"}

    ran = subprocess.run(
        ["/bin/sh", "-c", sync.FAR_COMMAND], input=b"the request", capture_output=True, env=env, check=True
    )

    word, path, request = ran.stdout.decode().split("|")
    assert word == "far-end" and request == "the request"
    assert path.split(":")[:2] == [f"{home}/.local/bin", f"{home}/tools"]


def test_an_answer_follows_its_repository_to_a_new_key(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    sent = answered_here()

    def renamed(name: str, request: dict[str, Any]) -> dict[str, Any]:
        """The machine after a second folder of the same name was watched: the key gained a prefix."""
        asked = {**request, "key": "some-repo"} if request.get("key") == "x.some-repo" else request
        reply = far.ask(name, {**asked, "have": {}, "have_files": {}} if asked["do"] == "pull" else asked)
        for repo in reply.get("repos", []):
            repo["key"] = "x.some-repo"
        return reply

    turn("far", renamed)
    turn("far", renamed)

    assert [line["id"] for line in inbox_there(far, scan)] == [sent]
    assert not copy_of().exists() and copy_of(repo="x.some-repo").is_dir()


def test_a_text_file_a_loop_names_in_its_own_folder_is_copied(scan: Path, far: Far) -> None:
    there(scan, "plan.md").write_text("The plan.\n", encoding="utf-8")
    name_files(scan, ".loops/scan/plan.md")

    turn("far", far.ask)
    turn("far", far.ask)

    assert (copy_of() / "plan.md").read_text(encoding="utf-8") == "The plan.\n"


def test_a_reply_cannot_name_one_of_a_loops_three_files_as_a_named_file(scan: Path, far: Far) -> None:
    turn("far", far.ask)
    manifest = (copy_of() / "loop.json").read_text(encoding="utf-8")
    events = {"from": 0, "text": (copy_of() / "events.jsonl").read_text(encoding="utf-8")}
    for name in (".loops/scan/loop.json", ".loops/scan/LOOP.JSON", ".loops/scan/inbox.jsonl", ".loops/x.md"):
        files = {"names": [name], "texts": {name: '{"planted": true}\n'}}

        turn("far", hostile(manifest=manifest, events=events, files=files))

        assert (copy_of() / "loop.json").read_text(encoding="utf-8") == manifest
        assert not (copy_of() / "inbox.jsonl").exists() and not (copy_of().parent / "x.md").exists()


def test_a_second_repository_whose_key_differs_only_in_case_is_left_out(scan: Path, far: Far) -> None:
    def twice(name: str, request: dict[str, Any]) -> dict[str, Any]:
        reply = far.ask(name, request)
        if request["do"] == "pull":
            reply["repos"] = [*reply["repos"], {**reply["repos"][0], "key": "Some-Repo"}]
        return reply

    heard = turn("far", twice)

    assert heard.loops == 1 and any("Some-Repo" in what for what in heard.left_out)


def test_a_line_is_delivered_under_a_lock_on_the_inbox(
    scan: Path, far: Far, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn("far", far.ask)
    answered_here()
    locked: list[bool] = []
    append = store.append_line

    def watching(path: Path, line: str) -> None:
        with path.open("a", encoding="utf-8") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked.append(False)
            except BlockingIOError:
                locked.append(True)
        append(path, line)

    monkeypatch.setattr(store, "append_line", watching)

    turn("far", far.ask)

    assert locked == [True]


def test_a_machine_that_is_no_longer_named_keeps_no_record(scan: Path, far: Far, near: Path) -> None:
    turn("far", far.ask)
    shutil.rmtree(folder_of("far"))
    near.write_text("machines: []\n", encoding="utf-8")

    turn("far", far.ask)

    assert not folder_of("far").exists()
