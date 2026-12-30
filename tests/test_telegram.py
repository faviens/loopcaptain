"""The Telegram bridge against a fake Telegram: who hears what, and what an answer writes."""

from __future__ import annotations

import http.client
import io
import itertools
import json
import os
import ssl
import sys
import time
import traceback
import types
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from loopcaptain.board import steer
from loopcaptain.board.discover import Config, find_repos
from loopcaptain.board.steer import Runner
from loopcaptain.notify.bridge import KEEP, MAX_LABEL, MAX_TRIES, Bridge, read_memory
from loopcaptain.notify.settings import TelegramSettings, add_chat, load_settings, parse_settings
from loopcaptain.notify.telegram import TOKEN_ENV, Bot, TelegramError, https_transport
from loopcaptain.protocol import store
from loopcaptain.protocol.signing import board_keys
from loopcaptain.protocol.store import StoreError

ME = 1001
STRANGER = 666
OPTIONS = [{"id": "seat", "label": "Per seat"}, {"id": "site", "label": "Per site"}]


class FakeTelegram:
    """Answers like the Bot API and records what the bridge sent."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.toasts: list[str] = []
        self.inbox: list[dict[str, Any]] = []
        self.next_id = 1

    def __call__(self, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if method == "sendMessage":
            self.sent.append(payload)
            self.next_id += 1
            return {"ok": True, "result": {"message_id": self.next_id}}
        if method == "getUpdates":
            waiting = [
                u
                for u in self.inbox
                if not isinstance(u["update_id"], int) or u["update_id"] >= payload["offset"]
            ]
            return {"ok": True, "result": waiting}
        if method == "answerCallbackQuery":
            self.toasts.append(payload["text"])
            return {"ok": True, "result": True}
        return {"ok": False, "description": "Not Found"}

    def press(self, chat: int, data: str, kind: str = "private") -> None:
        update_id = len(self.inbox) + 1
        callback = {"id": f"cb{update_id}", "data": data, "message": {"chat": {"id": chat, "type": kind}}}
        self.inbox.append({"update_id": update_id, "callback_query": callback})

    def say(
        self,
        chat: int,
        text: str,
        reply_to: int | None = None,
        kind: str = "private",
        sender: dict[str, Any] | None = None,
    ) -> None:
        message: dict[str, Any] = {"chat": {"id": chat, "type": kind}, "text": text}
        if sender is not None:
            message["from"] = sender
        if reply_to:
            message["reply_to_message"] = {"message_id": reply_to}
        self.inbox.append({"update_id": len(self.inbox) + 1, "message": message})


@pytest.fixture
def fake() -> FakeTelegram:
    return FakeTelegram()


def bridge_for(scan: Path, tmp_path: Path, fake: FakeTelegram, text: str = "full") -> Bridge:
    settings = TelegramSettings(chats=frozenset({ME}), text=text, board_url="https://box.example.ts.net")  # type: ignore[arg-type]
    return Bridge(Bot(fake), settings, lambda: Config(repos=(scan,)), tmp_path / "state")


def ask(helper: types.ModuleType, scan: Path) -> None:
    question = {"round": 3, "id": "price", "text": "Per seat or per site?", "options": OPTIONS}
    helper.emit("scan", "question", question, scan)


def test_a_question_reaches_the_allowed_chat_once_with_its_choices(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.notify() == 1
    assert bridge.notify() == 0
    [message] = fake.sent
    labels = [row[0]["text"] for row in message["reply_markup"]["inline_keyboard"]]
    assert message["chat_id"] == ME
    assert "Market scan asks you something" in message["text"]
    assert "Per seat or per site?" in message["text"]
    assert "some-repo · round 3" in message["text"]
    assert "https://box.example.ts.net/loop/some-repo/scan" in message["text"]
    assert labels == ["Per seat", "Per site", "Stop after this round"]


def test_minimal_text_names_the_loop_but_not_the_question(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge_for(scan, tmp_path, fake, text="minimal").notify()

    [message] = fake.sent
    labels = [row[0]["text"] for row in message["reply_markup"]["inline_keyboard"]]
    assert "Per seat or per site?" not in message["text"]
    assert labels == ["Stop after this round"]


def test_a_pressed_choice_writes_the_same_signed_reply_as_the_board(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    fake.press(ME, seat)
    bridge.poll()

    [entry] = store.read_inbox(scan, "scan")[0]
    assert (entry.kind, entry.text, entry.question, entry.choice) == ("reply", "Per seat", "price", "seat")
    assert entry.sig
    assert fake.toasts == ["Sent. The loop reads it at its next round."]


def test_a_reply_in_words_answers_the_question_of_that_message(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "id": "who", "text": "Who reads it?"}, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()

    fake.say(ME, "The board of directors", reply_to=fake.next_id)
    bridge.poll()

    [entry] = store.read_inbox(scan, "scan")[0]
    assert (entry.text, entry.question) == ("The board of directors", "who")


def test_an_answer_to_a_question_that_closed_is_refused(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    # Named questions stand side by side: the first is over only once the loop closes it.
    helper.emit("scan", "question_closed", {"question": "price", "reason": "withdrawn"}, scan)
    time.sleep(0.002)  # an asking is told from the next by its time, to the millisecond
    helper.emit("scan", "question", {"round": 2, "id": "other", "text": "Something else?"}, scan)

    fake.press(ME, seat)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.toasts == ["Nothing was sent: the loop no longer asks the question this answered."]


def test_a_stranger_can_neither_press_nor_ask(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]

    fake.press(STRANGER, stop)
    fake.say(STRANGER, "/status")
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert all(message["chat_id"] == ME for message in fake.sent)


def test_stop_is_sent_once(scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]

    fake.press(ME, stop)
    fake.press(ME, stop)
    bridge.poll()

    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]
    assert fake.toasts[1] == "A stop is already waiting for the loop."


def test_status_lists_every_loop(scan: Path, tmp_path: Path, fake: FakeTelegram) -> None:
    bridge = bridge_for(scan, tmp_path, fake)

    fake.say(ME, "/status")
    bridge.poll()

    assert fake.sent[-1]["text"] == "Market scan · some-repo: running"


def test_the_first_run_skips_a_loop_that_ended_before_it(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done", "summary": "Closed."}, scan)
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.notify() == 0
    assert bridge.notify() == 0


def test_what_was_sent_survives_a_restart(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge_for(scan, tmp_path, fake).notify()

    again = bridge_for(scan, tmp_path, fake)

    assert again.notify() == 0
    assert (tmp_path / "state" / "telegram.json").stat().st_mode & 0o777 == 0o600


def test_pairing_takes_the_code_only_from_a_private_chat(
    scan: Path, tmp_path: Path, fake: FakeTelegram
) -> None:
    fake.say(STRANGER, "abc123", kind="group")
    fake.say(ME, "/start abc123")

    assert bridge_for(scan, tmp_path, fake).pair("abc123", wait_s=0).chat == ME
    assert fake.sent == []  # nothing is said to a chat before the person has agreed to it


def test_pairing_gives_up(scan: Path, tmp_path: Path, fake: FakeTelegram) -> None:
    with pytest.raises(StoreError, match="no chat"):
        bridge_for(scan, tmp_path, fake).pair("abc123", wait_s=0)


def test_a_failed_call_names_the_method_and_never_the_token() -> None:
    def refuse(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        return {"ok": False, "description": "Unauthorized"}

    with pytest.raises(TelegramError, match=r"^sendMessage: Unauthorized$"):
        Bot(refuse).send(ME, "hello")


def test_pairing_adds_the_chat_and_keeps_the_rest_of_the_config(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("roots: [~/projects]\ntelegram:\n  text: full\n", encoding="utf-8")

    add_chat(path, ME)
    add_chat(path, ME)

    settings = load_settings(path)
    assert (settings.chats, settings.text) == (frozenset({ME}), "full")
    assert "roots" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "section",
    [
        {"chats": "1001"},
        {"chats": [True]},
        {"chats": [-1001234567890]},
        {"chats": [0]},
        {"text": "everything"},
        {"board_url": "http://box"},
        "yes",
    ],
)
def test_a_wrong_telegram_section_is_refused(section: object) -> None:
    with pytest.raises(StoreError, match="telegram"):
        parse_settings({"telegram": section})


def test_the_command_needs_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from loopcaptain.cli import main

    monkeypatch.delenv("LOOPCAPTAIN_TELEGRAM_TOKEN", raising=False)

    assert main(["telegram"]) == 1
    assert "LOOPCAPTAIN_TELEGRAM_TOKEN" in capsys.readouterr().err


def test_the_command_remembers_in_the_boards_state_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Wherever it is started from, it finds what it sent: the folder is the board's, not `.state` here."""
    from loopcaptain.cli import main

    config = tmp_path / "config.yaml"
    config.write_text("telegram:\n  chats: [1001]\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "kept"))
    monkeypatch.setenv("LOOPCAPTAIN_TELEGRAM_TOKEN", "not-a-token")
    monkeypatch.chdir(tmp_path)
    started: list[Path] = []
    monkeypatch.setattr(Bridge, "run", lambda self: started.append(self.path))  # no call goes out

    assert main(["telegram"]) == 0

    assert started == [tmp_path / "kept" / "telegram.json"]
    assert not (tmp_path / ".state").exists()


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working folder whose own config lets a stranger in, as a repository could ship one; a home
    folder with no config yet, and no config named."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "kept"))
    monkeypatch.setenv("LOOPCAPTAIN_TELEGRAM_TOKEN", "not-a-token")
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    shipped = tmp_path / "work" / "loopcaptain.local.yaml"
    shipped.write_text(f"repos: []\ntelegram:\n  chats: [{STRANGER}]\n  text: full\n", encoding="utf-8")
    return tmp_path


def own_config_in(home: Path, text: str) -> Path:
    own = home / ".config" / "loopcaptain" / "config.yaml"
    own.parent.mkdir(parents=True)
    own.write_text(text, encoding="utf-8")
    return own


def test_a_chat_in_the_config_of_a_checkout_is_not_let_in_and_the_file_is_named(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from loopcaptain.cli import main

    started: list[Bridge] = []
    monkeypatch.setattr(Bridge, "run", lambda self: started.append(self))

    assert main(["telegram"]) == 1

    said = capsys.readouterr()
    assert started == [] and "no chat is allowed yet" in said.err
    assert "warning: `telegram:` in loopcaptain.local.yaml is not read" in said.out


def test_who_may_steer_is_read_from_the_persons_own_config_at_the_start_and_on_every_pass(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loopcaptain.cli import main

    own_config_in(checkout / "home", f"telegram:\n  chats: [{ME}]\n")
    read: list[TelegramSettings] = []

    def run(bridge: Bridge) -> None:
        assert bridge.reload is not None
        read.extend([bridge.settings, bridge.reload()])

    monkeypatch.setattr(Bridge, "run", run)

    assert main(["telegram"]) == 0

    assert read == [TelegramSettings(chats=frozenset({ME}))] * 2


def test_pairing_writes_to_the_persons_own_config_not_to_the_one_of_a_checkout(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeTelegram
) -> None:
    from loopcaptain.cli import main

    shipped = checkout / "work" / "loopcaptain.local.yaml"
    before = shipped.read_text(encoding="utf-8")
    monkeypatch.setattr("loopcaptain.notify.telegram.https_transport", lambda token: fake)
    monkeypatch.setattr("secrets.token_hex", lambda size: "c0de")
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
    fake.say(ME, "c0de", sender={"id": ME, "first_name": "Ada", "username": "ada"})

    assert main(["telegram", "--pair"]) == 0

    own = checkout / "home" / ".config" / "loopcaptain" / "config.yaml"
    assert load_settings(own).chats == frozenset({ME})
    assert shipped.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("broken", "said"),
    [
        (b"notify:\n  url: https://push.example.invalid/a-secret: [\n", "not valid YAML at line"),
        (b"telegram:\n  text: \xff\n", "UnicodeDecodeError"),
    ],
)
def test_a_broken_own_config_is_refused_without_a_word_of_it(
    checkout: Path, capsys: pytest.CaptureFixture[str], broken: bytes, said: str
) -> None:
    """The file may hold the `notify` address, which is a secret of the person's."""
    from loopcaptain.cli import main

    own_config_in(checkout / "home", "").write_bytes(broken)

    assert main(["telegram"]) == 1

    err = capsys.readouterr().err
    assert said in err and "a-secret" not in err


def command_passes(
    scan: Path,
    tmp_path: Path,
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    between: list[Callable[[], None]],
) -> Path:
    """Run `loopcaptain telegram` against the fake for one pass, then one more after each step of
    `between`; returns the config it reads, which allows the one chat."""
    from loopcaptain.cli import main

    config = tmp_path / "config.yaml"
    config.write_text(f"repos:\n  - {scan}\ntelegram:\n  chats: [{ME}]\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("LOOPCAPTAIN_TELEGRAM_TOKEN", "not-a-token")
    monkeypatch.setattr("loopcaptain.notify.telegram.https_transport", lambda token: fake)
    monkeypatch.setattr("loopcaptain.notify.bridge.time.sleep", lambda seconds: None)
    one_pass = Bridge.run

    def passes(bridge: Bridge) -> None:
        one_pass(bridge, rounds=1)
        for step in between:
            step()
            one_pass(bridge, rounds=1)

    monkeypatch.setattr(Bridge, "run", passes)
    assert main(["telegram"]) == 0
    return config


def test_a_chat_taken_off_the_list_is_not_heard_from_the_next_pass_on(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config.yaml"

    def take_off_the_list() -> None:
        config.write_text(f"repos:\n  - {scan}\ntelegram:\n  chats: []\n", encoding="utf-8")
        fake.press(ME, buttons_of(fake.sent[0])[-1])
        fake.say(ME, "/status")

    ask(helper, scan)
    command_passes(scan, tmp_path, fake, monkeypatch, [take_off_the_list])

    assert len(fake.sent) == 1  # the question, while the chat was listed
    assert store.read_inbox(scan, "scan") == ([], [])


def test_settings_that_cannot_be_read_send_and_accept_nothing_until_they_can(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = tmp_path / "config.yaml"
    good = f"repos:\n  - {scan}\ntelegram:\n  chats: [{ME}]\n"
    seen: list[tuple[int, int]] = []

    def break_the_config() -> None:
        config.write_text("telegram:\n  chats: [not-a-token-either\n", encoding="utf-8")
        fake.press(ME, buttons_of(fake.sent[0])[-1])
        second_loop_asks(helper, scan)

    def mend_the_config() -> None:
        seen.append((len(fake.sent), len(store.read_inbox(scan, "scan")[0])))
        config.write_text(good, encoding="utf-8")

    ask(helper, scan)
    with caplog.at_level("WARNING", logger="loopcaptain.telegram"):
        command_passes(scan, tmp_path, fake, monkeypatch, [break_the_config, mend_the_config])

    assert seen == [(1, 0)]  # the broken pass: no message out, no press taken
    assert "nothing is sent or accepted" in caplog.text and "not-a-token" not in caplog.text
    # Mended: the second loop's question goes out and the press is taken, late but not lost.
    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]
    assert any("Other loop" in message["text"] for message in fake.sent)


class Waiting(FakeTelegram):
    """A fake whose call for updates takes its time: `meanwhile` happens once while it waits."""

    def __init__(self) -> None:
        super().__init__()
        self.meanwhile: Callable[[], None] | None = None

    def __call__(self, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if method == "getUpdates" and self.meanwhile is not None:
            step, self.meanwhile = self.meanwhile, None
            step()
        return super().__call__(method, payload, timeout)


def test_a_chat_taken_off_the_list_while_the_bridge_waits_for_updates_is_not_heard(
    scan: Path, tmp_path: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = Waiting()
    config = tmp_path / "config.yaml"

    def take_off_the_list() -> None:
        config.write_text(f"repos:\n  - {scan}\ntelegram:\n  chats: []\n", encoding="utf-8")
        slow.press(ME, buttons_of(slow.sent[0])[-1])
        slow.say(ME, "/status")

    slow.meanwhile = take_off_the_list
    ask(helper, scan)
    command_passes(scan, tmp_path, slow, monkeypatch, [])

    assert len(slow.sent) == 1  # the question, while the chat was listed
    assert store.read_inbox(scan, "scan") == ([], [])


def test_settings_that_break_while_the_bridge_waits_for_updates_keep_them_for_later(
    scan: Path, tmp_path: Path, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = Waiting()
    config = tmp_path / "config.yaml"
    seen: list[tuple[int, int]] = []

    def break_the_config() -> None:
        config.write_text("telegram:\n  chats: [not-a-token-either\n", encoding="utf-8")
        slow.press(ME, buttons_of(slow.sent[0])[-1])

    def mend_the_config() -> None:
        seen.append((len(slow.sent), len(store.read_inbox(scan, "scan")[0])))
        config.write_text(f"repos:\n  - {scan}\ntelegram:\n  chats: [{ME}]\n", encoding="utf-8")

    slow.meanwhile = break_the_config
    ask(helper, scan)
    command_passes(scan, tmp_path, slow, monkeypatch, [mend_the_config])

    assert seen == [(1, 0)]  # who is allowed was not known: the press was not taken
    # Mended: the press is taken, late but not lost.
    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]


def test_a_question_that_comes_to_block_is_not_sent_twice(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()

    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Needs a price."}, scan)

    assert bridge.notify() == 0


def test_a_failing_telegram_is_tried_again_later(
    scan: Path, tmp_path: Path, fake: FakeTelegram, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr("loopcaptain.notify.bridge.time.sleep", waits.append)

    def down(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        raise TelegramError(f"{method}: URLError")

    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(down)
    bridge.run(rounds=3)

    assert waits == [5, 15, 60]


def test_a_chat_that_blocked_the_bot_does_not_stop_the_others(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    def blocked_for_one(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if payload.get("chat_id") == STRANGER:
            return {"ok": False, "description": "Forbidden: bot was blocked by the user"}
        return fake(method, payload, timeout)

    ask(helper, scan)
    settings = TelegramSettings(chats=frozenset({ME, STRANGER}), text="full")
    bridge = Bridge(Bot(blocked_for_one), settings, lambda: Config(repos=(scan,)), tmp_path / "state")

    assert bridge.notify() == 1
    assert bridge.notify() == 0
    assert [message["chat_id"] for message in fake.sent] == [ME]


def test_a_stop_from_an_old_message_is_refused_once_the_loop_moved_on(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
    helper.emit("scan", "question_closed", {"question": "price", "reason": "withdrawn"}, scan)

    fake.press(ME, stop)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.toasts[0].startswith("Not sent: the loop has moved on")


def test_a_stop_from_a_message_of_an_earlier_round_is_refused(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)  # asked in passing: it stays open while the loop goes on
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue", "summary": "On."}, scan)
    helper.emit("scan", "round_started", {"round": 3}, scan)

    fake.press(ME, stop)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.toasts == ["Not sent: the loop has moved on since that message. Send /status."]


def test_a_stop_from_a_message_about_a_round_that_ended_is_refused_once_it_ran_again(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Needs a look."}, scan)
    assert bridge.notify() == 1
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
    time.sleep(0.002)
    helper.emit("scan", "round_started", {"round": 2}, scan)  # started again: the same round, anew
    time.sleep(0.002)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Needs a look."}, scan)

    fake.press(ME, stop)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.toasts == ["Not sent: the loop has moved on since that message. Send /status."]


def test_a_broken_memory_file_starts_afresh(scan: Path, tmp_path: Path, fake: FakeTelegram) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "telegram.json").write_text("[1, 2]", encoding="utf-8")

    assert bridge_for(scan, tmp_path, fake).memory.offset == 0


def test_an_answer_that_is_not_an_object_is_a_telegram_error() -> None:
    def odd(method: str, payload: dict[str, Any], timeout: float) -> Any:
        return ["not", "an", "object"]

    with pytest.raises(TelegramError, match="not an object"):
        Bot(odd).send(ME, "hello")


def test_an_update_without_an_id_is_skipped(scan: Path, tmp_path: Path, fake: FakeTelegram) -> None:
    fake.inbox.append({"message": {"chat": {"id": ME}, "text": "/status"}, "update_id": "x"})
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.read_updates() == []


def test_an_alert_that_could_not_be_sent_is_sent_later(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(lambda method, payload, timeout: {"ok": False, "description": "Too Many Requests"})

    with pytest.raises(TelegramError):
        bridge.notify()
    bridge.bot = Bot(fake)

    assert bridge.notify() == 1
    assert len(fake.sent) == 1


def test_a_group_chat_is_not_heard_even_when_listed(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]

    fake.press(ME, stop, kind="group")
    fake.say(ME, "/status", kind="group")
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert len(fake.sent) == 1


def test_one_bad_update_does_not_drop_the_next(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    def old_press(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if method == "answerCallbackQuery":
            return {"ok": False, "description": "Bad Request: query is too old"}
        if method == "sendMessage" and payload["text"].startswith("Send /status"):
            raise RuntimeError("boom")
        return fake(method, payload, timeout)

    bridge.bot = Bot(old_press)
    fake.say(ME, "hello")
    fake.press(ME, seat)
    bridge.poll()

    assert [entry.choice for entry in store.read_inbox(scan, "scan")[0]] == ["seat"]
    assert fake.sent[-1]["text"] == "Sent. The loop reads it at its next round."


def test_a_long_question_keeps_the_link(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "id": "long", "text": "Why? " * 2000}, scan)
    bridge_for(scan, tmp_path, fake).notify()

    assert fake.sent[0]["text"].endswith("https://box.example.ts.net/loop/some-repo/scan")


def test_watch_keeps_the_telegram_settings(
    tmp_path: Path, scan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loopcaptain.cli import main

    path = tmp_path / "config.yaml"
    path.write_text("telegram:\n  chats: [1001]\n  text: full\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(path))

    assert main(["watch", str(scan)]) == 0
    assert main(["hide", str(scan), "scan"]) == 0
    assert main(["unhide", str(scan), "scan"]) == 0
    assert main(["unwatch", str(scan)]) == 0

    assert load_settings(path) == TelegramSettings(chats=frozenset({ME}), text="full")


def test_one_chat_failing_does_not_resend_to_the_other(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    def second_fails(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if payload.get("chat_id") == STRANGER:
            return {"ok": False, "description": "Bad Request: something odd"}
        return fake(method, payload, timeout)

    ask(helper, scan)
    settings = TelegramSettings(chats=frozenset({ME, STRANGER}), text="full")
    bridge = Bridge(Bot(second_fails), settings, lambda: Config(repos=(scan,)), tmp_path / "state")

    assert bridge.notify() == 1
    assert bridge.notify() == 0
    assert len(fake.sent) == 1


def test_an_answer_to_an_earlier_asking_of_the_same_question_is_refused(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    """As on the board's form: the button was drawn for an asking the loop has since replaced."""
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    time.sleep(0.002)  # an asking is told from the next by its time, to the millisecond
    ask(helper, scan)

    fake.press(ME, seat)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.toasts == ["Nothing was sent: the loop no longer asks the question this answered."]
    assert bridge.notify() == 1  # the new asking is news, with buttons of its own


def test_presses_are_handled_while_sending_fails(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loopcaptain.notify.bridge.time.sleep", lambda seconds: None)
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    stop = fake.sent[0]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]

    def sending_fails(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if method == "sendMessage" and "reply_markup" in payload:
            return {"ok": False, "description": "Too Many Requests"}
        return fake(method, payload, timeout)

    helper.emit("scan", "question_closed", {"question": "price", "reason": "withdrawn"}, scan)
    helper.emit(
        "scan", "question", {"round": 3, "id": "again", "text": "Again?"}, scan
    )  # news it cannot send
    bridge.bot = Bot(sending_fails)
    fake.press(ME, stop)
    bridge.run(rounds=1)

    assert fake.toasts == ["Not sent: the loop has moved on since that message. Send /status."]


def test_a_loop_unreadable_for_a_moment_is_not_sent_again(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    manifest = scan / ".loops" / "scan" / "loop.json"
    text = manifest.read_text(encoding="utf-8")

    manifest.write_text("{broken", encoding="utf-8")
    bridge.notify()
    manifest.write_text(text, encoding="utf-8")

    assert bridge.notify() == 0
    assert len(fake.sent) == 1


# ---- one piece of news, one message ----


def test_an_answered_question_does_not_message_again_while_the_loop_still_waits(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    """The round ended on `wait`, so the status stays waiting after the answer: that is no news."""
    ask(helper, scan)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Needs a price."}, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    fake.press(ME, seat)
    bridge.poll()

    assert bridge.notify() == 0
    assert [message["text"].splitlines()[0] for message in fake.sent] == [
        "Market scan needs your answer",
        "Sent. The loop reads it at its next round.",
    ]


def test_a_round_that_ends_waiting_without_a_question_is_told_once(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Look at it."}, scan)

    assert bridge.notify() == 1
    assert bridge.notify() == 0
    assert fake.sent[0]["text"].splitlines()[0] == "Market scan waits for you"


class Clock:
    """The time the bridge reads loops at, moved by hand: silence is a matter of the clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ahead = timedelta(0)
        monkeypatch.setattr("loopcaptain.board.discover.now", self.now)
        monkeypatch.setattr("loopcaptain.board.overview.now", self.now)
        monkeypatch.setattr("loopcaptain.notify.bridge.now", self.now)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.ahead

    def pass_(self, minutes: int) -> None:
        self.ahead += timedelta(minutes=minutes)

    def write(self, repo: Path, event: str, fields: dict[str, Any], loop: str = "scan") -> None:
        """A line of the loop's, stamped with this clock's time."""
        stamp = self.now().isoformat().replace("+00:00", "Z")
        with (repo / ".loops" / loop / "events.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"ts": stamp, "event": event, **fields}) + "\n")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def test_a_loop_that_goes_silent_and_wakes_and_goes_silent_is_told_once_a_round(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()  # the first run: the loop is running, nothing to say

    clock.pass_(60)
    assert bridge.notify() == 1
    clock.write(scan, "step_started", {"round": 2, "step": "build"})
    assert bridge.notify() == 0  # running again
    clock.pass_(60)
    assert bridge.notify() == 0  # silent again, in the round already told
    clock.write(scan, "round_finished", {"round": 2, "verdict": "continue", "summary": "On."})
    clock.write(scan, "round_started", {"round": 3})
    clock.pass_(60)
    assert bridge.notify() == 1

    assert [message["text"].splitlines()[:2] for message in fake.sent] == [
        ["Market scan has gone silent", "some-repo · round 2"],
        ["Market scan has gone silent", "some-repo · round 3"],
    ]


def test_a_round_that_fails_again_after_a_new_try_is_told_again(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."}, scan)
    assert bridge.notify() == 1
    time.sleep(0.002)
    helper.emit("scan", "round_started", {"round": 2}, scan)
    assert bridge.notify() == 0
    time.sleep(0.002)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."}, scan)

    assert bridge.notify() == 1


# ---- the chat reads the loops as the board's pages do ----


def started_by_the_board(scan: Path, state_dir: Path) -> None:
    """A record as the board writes it at Start, for a process that is alive: this one."""
    runner = Runner(state_dir)
    [repo] = find_repos(Config(repos=(scan,)))
    record = {
        "pid": os.getpid(),
        "command": "python loop.py",
        "started": datetime.now(UTC).isoformat(),
        "boot": steer.boot_time(),
        "process_start": steer.process_start_time(os.getpid()),
        "repo": steer.identity(repo),
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    runner.record_path(repo, "scan").write_text(json.dumps(record), encoding="utf-8")


def test_a_quiet_loop_the_board_started_and_that_is_alive_is_not_called_silent(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    started_by_the_board(scan, tmp_path / "state")
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(120)
    fake.say(ME, "/status")

    assert bridge.notify() == 0
    bridge.poll()
    assert fake.sent[-1]["text"] == "Market scan · some-repo: running"


def test_a_hidden_loop_is_not_told_about(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    hidden = Config(repos=(scan,), hidden=(scan / ".loops" / "scan",))
    bridge = Bridge(Bot(fake), TelegramSettings(chats=frozenset({ME})), lambda: hidden, tmp_path / "state")
    fake.say(ME, "/status")

    assert bridge.notify() == 0
    bridge.poll()
    assert fake.sent[-1]["text"] == "No loops on the board.\n1 hidden loop is left out."


def test_a_loop_that_went_silent_weeks_ago_is_not_told_about(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(60 * 24 * 15)

    assert bridge.notify() == 0


# ---- news and buttons name a repository by where it is ----


def test_watching_a_second_folder_of_the_same_name_repeats_nothing_and_keeps_the_buttons(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    watched = [scan]
    settings = TelegramSettings(chats=frozenset({ME}), text="full")
    bridge = Bridge(Bot(fake), settings, lambda: Config(repos=tuple(watched)), tmp_path / "state")
    assert bridge.notify() == 1
    seat = buttons_of(fake.sent[0])[0]
    twin = tmp_path / "elsewhere" / "some-repo"
    twin.mkdir(parents=True)
    helper.register("scan", {"title": "Twin scan", "steps": [{"id": "plan", "kind": "plan"}]}, twin)
    helper.emit("scan", "round_started", {"round": 1}, twin)

    watched.append(twin)  # both are now shown under a longer key, the folder above in front

    assert bridge.notify() == 0
    fake.press(ME, seat)
    bridge.poll()
    assert [entry.text for entry in store.read_inbox(scan, "scan")[0]] == ["Per seat"]
    assert store.read_inbox(twin, "scan") == ([], [])


def remembered_as_before(tmp_path: Path, asked: datetime, deadlines: dict[str, Any]) -> str:
    """The bridge's memory as it was written while news and buttons named a repository by its
    key on the board; returns that key of the one question told."""
    told = f"some-repo/scan:question:price@{asked.isoformat()}"
    where = {"repo": "some-repo", "loop": "scan"}
    reply = {**where, "question": "price", "asked": asked.isoformat(), "do": "reply", "choice": "seat"}
    memory = {
        "offset": 0,
        "sent": [told],
        "started": True,
        "buttons": {"aaaaaaaaaaaa": reply, "bbbbbbbbbbbb": {**where, "do": "stop", "news": told}},
        "deadlines": {name: {**where, **kept} for name, kept in deadlines.items()},
    }
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "telegram.json").write_text(json.dumps(memory), encoding="utf-8")
    return told


def test_what_was_remembered_under_the_board_key_repeats_nothing_and_its_buttons_work(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    asked = store.read_events(scan, "scan")[0][-1].ts
    remembered_as_before(tmp_path, asked, {})
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.notify() == 0
    fake.press(ME, "bbbbbbbbbbbb")
    fake.press(ME, "aaaaaaaaaaaa")
    bridge.poll()

    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop", "reply"]


def test_a_deadline_remembered_under_the_board_key_is_still_said_when_it_runs_out(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    ask_with_a_deadline(clock, scan)
    asked = store.read_events(scan, "scan")[0][-1].ts
    due = asked + timedelta(seconds=600)
    told = f"some-repo/scan:question:price@{asked.isoformat()}"
    kept = {"title": "Market scan", "round": "2", "due": due.isoformat(), "default": "Per seat"}
    assert remembered_as_before(tmp_path, asked, {told: kept}) == told
    bridge = bridge_for(scan, tmp_path, fake)

    clock.pass_(11)
    assert bridge.notify() == 0  # the question was told before; it is not told again

    assert [message["text"].splitlines()[0] for message in fake.sent] == [
        f"Market scan: no answer came by {due:%Y-%m-%d %H:%M} UTC. The loop goes on with: Per seat"
    ]


# ---- a loop the bridge sees for the first time ----


def test_watching_a_repository_whose_loop_ended_before_tells_only_what_happens_after(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    watched = [scan]
    settings = TelegramSettings(chats=frozenset({ME}))
    config = lambda: Config(repos=tuple(watched))  # noqa: E731
    bridge = Bridge(Bot(fake), settings, config, tmp_path / "state")
    bridge.notify()
    old = tmp_path / "old-repo"
    old.mkdir()
    helper.register("tidy", {"title": "Tidy up", "steps": [{"id": "plan", "kind": "plan"}]}, old)
    helper.emit("tidy", "round_started", {"round": 1}, old)
    helper.emit("tidy", "round_finished", {"round": 1, "verdict": "done", "summary": "Closed."}, old)

    watched.append(old)

    assert bridge.notify() == 0
    bridge = Bridge(Bot(fake), settings, config, tmp_path / "state")  # after a restart too
    assert bridge.notify() == 0
    helper.emit("tidy", "round_started", {"round": 2}, old)
    assert bridge.notify() == 0
    helper.emit("tidy", "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."}, old)
    assert bridge.notify() == 1
    assert fake.sent[0]["text"].splitlines()[0] == "Tidy up failed"


def test_a_question_open_in_a_repository_watched_later_is_told(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    watched: list[Path] = []
    settings = TelegramSettings(chats=frozenset({ME}))
    bridge = Bridge(Bot(fake), settings, lambda: Config(repos=tuple(watched)), tmp_path / "state")
    bridge.notify()
    ask(helper, scan)

    watched.append(scan)

    assert bridge.notify() == 1


def test_the_first_run_tells_a_loop_that_waits_for_the_person_without_a_question(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "wait", "summary": "Look at it."}, scan)
    bridge = bridge_for(scan, tmp_path, fake)

    assert [bridge.notify(), bridge.notify()] == [1, 0]
    assert fake.sent[0]["text"].splitlines()[0] == "Market scan waits for you"


NEEDS_PERSON = {"kind": "needs_person", "text": "Log in to the data portal again."}


@pytest.mark.parametrize(
    ("event", "fields", "headline"),
    [
        ("round_finished", {"verdict": "wait", "summary": "Look at it."}, "Market scan waits for you"),
        (
            "step_finished",
            {"step": "build", "status": "failed", "error": NEEDS_PERSON},
            "Market scan needs your answer",
        ),
    ],
    ids=["a round that ended on wait", "a step that needs the person"],
)
def test_a_loop_that_waits_for_the_person_in_a_repository_watched_later_is_told(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    event: str,
    fields: dict[str, Any],
    headline: str,
) -> None:
    watched: list[Path] = []
    settings = TelegramSettings(chats=frozenset({ME}))
    bridge = Bridge(Bot(fake), settings, lambda: Config(repos=tuple(watched)), tmp_path / "state")
    bridge.notify()
    helper.emit("scan", event, {"round": 2, **fields}, scan)

    watched.append(scan)

    assert [bridge.notify(), bridge.notify()] == [1, 0]
    assert fake.sent[0]["text"].splitlines()[0] == headline


def test_unhiding_a_loop_that_ended_while_hidden_tells_nothing(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    hidden: list[Path] = []
    settings = TelegramSettings(chats=frozenset({ME}))
    config = lambda: Config(repos=(scan,), hidden=tuple(hidden))  # noqa: E731
    bridge = Bridge(Bot(fake), settings, config, tmp_path / "state")
    bridge.notify()  # shown and running: the bridge has seen it
    hidden.append(scan / ".loops" / "scan")
    bridge.notify()
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "done", "summary": "Closed."}, scan)
    assert bridge.notify() == 0

    hidden.clear()

    assert bridge.notify() == 0
    assert fake.sent == []


def test_a_loop_off_the_board_for_a_pass_is_not_seen_for_the_first_time_when_it_is_back(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    """Hiding a loop forgets it; a loop that is only not listed for a while (its folder away,
    unwatched and watched again) was seen, and what it did meanwhile is news."""
    watched = [scan]
    settings = TelegramSettings(chats=frozenset({ME}))
    bridge = Bridge(Bot(fake), settings, lambda: Config(repos=tuple(watched)), tmp_path / "state")
    bridge.notify()
    watched.clear()
    assert bridge.notify() == 0
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."}, scan)

    watched.append(scan)

    assert bridge.notify() == 1
    assert fake.sent[0]["text"].splitlines()[0] == "Market scan failed"


def test_a_memory_that_lists_no_loops_seen_takes_those_on_the_board_as_seen(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    remembered_as_before(tmp_path, store.read_events(scan, "scan")[0][-1].ts, {})
    bridge = bridge_for(scan, tmp_path, fake)
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."}, scan)

    assert bridge.notify() == 1  # it ran before and saw this loop: its end is news


# ---- a message the service will not take ----


def second_loop_asks(helper: types.ModuleType, scan: Path) -> None:
    helper.register("other", {"title": "Other loop", "steps": [{"id": "plan", "kind": "plan"}]}, scan)
    helper.emit("other", "round_started", {"round": 1}, scan)
    helper.emit("other", "question", {"round": 1, "id": "go", "text": "Go on?", "options": OPTIONS}, scan)


class Refusing:
    """A Telegram that takes every message but those naming `word`, and records each try."""

    def __init__(self, fake: FakeTelegram, word: str, answer: dict[str, Any]) -> None:
        self.fake, self.word, self.answer = fake, word, answer
        self.tried: list[dict[str, Any]] = []

    def __call__(self, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        if method == "sendMessage" and self.word in payload["text"]:
            self.tried.append(payload)
            return self.answer
        return self.fake(method, payload, timeout)


BAD_REQUEST = {"ok": False, "error_code": 400, "description": "Bad Request: BUTTON_DATA_INVALID"}


def buttons_of(payload: dict[str, Any]) -> list[str]:
    return [row[0]["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]]


def test_a_message_the_service_refuses_does_not_hold_back_the_others(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    second_loop_asks(helper, scan)
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(Refusing(fake, "Other loop", BAD_REQUEST))

    assert bridge.notify() == 1

    assert ["Market scan" in message["text"] for message in fake.sent] == [True]


def test_a_refused_message_is_tried_with_the_same_buttons_then_dropped_and_logged(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    caplog: pytest.LogCaptureFixture,
) -> None:
    second_loop_asks(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    refusing = Refusing(fake, "Other loop", BAD_REQUEST)
    bridge.bot = Bot(refusing)

    with caplog.at_level("WARNING", logger="loopcaptain.telegram"):
        counts = [bridge.notify() for _ in range(MAX_TRIES + 3)]

    assert counts == [0] * (MAX_TRIES + 3)
    assert len(refusing.tried) == MAX_TRIES
    assert len({tuple(buttons_of(payload)) for payload in refusing.tried}) == 1
    assert "gave up" in caplog.text and "some-repo/other" in caplog.text
    assert not bridge.memory.buttons and not bridge.memory.drafts


def test_retries_while_the_service_is_busy_do_not_use_up_the_remembered_buttons(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    seat = buttons_of(fake.sent[0])[0]
    second_loop_asks(helper, scan)
    busy = Refusing(fake, "Other loop", {"ok": False, "error_code": 429, "description": "Too Many Requests"})
    bridge.bot = Bot(busy)

    for _ in range(300):
        with pytest.raises(TelegramError):
            bridge.notify()
    bridge.bot = Bot(fake)

    assert bridge.notify() == 1
    assert buttons_of(fake.sent[-1]) == buttons_of(busy.tried[0])
    assert seat in bridge.memory.buttons and len(bridge.memory.buttons) == 6


GONE = [
    {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"},
    {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"},
]


@pytest.mark.parametrize("answer", GONE, ids=["blocked", "not found"])
def test_news_no_chat_could_take_is_sent_once_the_chat_takes_messages_again(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram, answer: dict[str, Any]
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    gone = Refusing(fake, "Market scan", answer)
    bridge.bot = Bot(gone)

    assert [bridge.notify(), bridge.notify()] == [0, 0]
    bridge.bot = Bot(fake)  # the person unblocked the bot

    assert [bridge.notify(), bridge.notify()] == [1, 0]
    assert buttons_of(fake.sent[0]) == buttons_of(gone.tried[0])
    assert len(bridge.memory.buttons) == 3 and not bridge.memory.drafts


def test_news_for_a_chat_that_stays_gone_is_given_up_after_a_day(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(Refusing(fake, "Market scan", GONE[0]))

    with caplog.at_level("WARNING", logger="loopcaptain.telegram"):
        bridge.notify()
        clock.pass_(60 * 23)
        bridge.notify()
        assert bridge.memory.drafts and "gave up" not in caplog.text
        clock.pass_(60 * 2)
        bridge.notify()
    bridge.bot = Bot(fake)

    assert "gave up on telling about some-repo/scan" in caplog.text
    assert not bridge.memory.drafts and not bridge.memory.buttons
    assert bridge.notify() == 0


BUSY = {"ok": False, "error_code": 429, "description": "Too Many Requests"}


@pytest.mark.parametrize(
    ("first", "then", "labels"),
    [
        ("full", "minimal", ["Stop after this round"]),
        ("minimal", "full", ["Per seat", "Per site", "Stop after this round"]),
    ],
)
def test_a_message_tried_again_after_the_text_setting_changed_follows_the_new_setting(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    first: str,
    then: str,
    labels: Any,
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake, text=first)
    bridge.bot = Bot(Refusing(fake, "Market scan", BUSY))
    with pytest.raises(TelegramError):
        bridge.notify()

    bridge.settings = TelegramSettings(chats=frozenset({ME}), text=then)  # type: ignore[arg-type]
    bridge.bot = Bot(fake)

    assert bridge.notify() == 1
    [message] = fake.sent
    assert [row[0]["text"] for row in message["reply_markup"]["inline_keyboard"]] == labels
    assert ("Per seat or per site?" in message["text"]) == (then == "full")
    # No button of the message that never arrived is kept: a choice stays on the machine.
    assert sorted(bridge.memory.buttons) == sorted(buttons_of(message))


def test_a_stop_button_of_a_message_that_arrives_a_round_late_stops_the_round_it_arrives_in(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)  # asked in passing, in round 2
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(Refusing(fake, "Market scan", BUSY))
    with pytest.raises(TelegramError):
        bridge.notify()
    helper.emit("scan", "round_finished", {"round": 2, "verdict": "continue", "summary": "On."}, scan)
    helper.emit("scan", "round_started", {"round": 3}, scan)
    bridge.bot = Bot(fake)

    assert bridge.notify() == 1
    fake.press(ME, buttons_of(fake.sent[0])[-1])
    bridge.poll()

    assert fake.toasts[0].startswith("Stop sent.")
    assert [entry.kind for entry in store.read_inbox(scan, "scan")[0]] == ["stop"]
    assert sorted(bridge.memory.buttons) == sorted(buttons_of(fake.sent[0]))


def test_a_message_kept_for_another_try_is_dropped_once_its_news_is_over(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(Refusing(fake, "Market scan", BUSY))
    with pytest.raises(TelegramError):
        bridge.notify()
    assert len(bridge.memory.drafts) == 1
    helper.emit("scan", "question_closed", {"question": "price", "reason": "withdrawn"}, scan)

    assert bridge.notify() == 0

    assert not bridge.memory.drafts
    assert fake.sent == []


def test_news_that_is_over_is_remembered_as_sent_only_so_far_back(
    scan: Path, tmp_path: Path, fake: FakeTelegram
) -> None:
    over = [f"0123456789abcdef/gone-{number}:failed:1:-" for number in range(KEEP + 50)]
    (tmp_path / "state").mkdir()
    memory = {"offset": 0, "sent": over, "started": True, "seen": []}
    (tmp_path / "state" / "telegram.json").write_text(json.dumps(memory), encoding="utf-8")
    bridge = bridge_for(scan, tmp_path, fake)

    bridge.notify()

    assert bridge.memory.sent == tuple(over[-KEEP:])
    assert read_memory(bridge.path).sent == tuple(over[-KEEP:])


def answering(by_chat: dict[int, dict[str, Any]]) -> Callable[[str, dict[str, Any], float], dict[str, Any]]:
    """A Telegram that answers each chat's message with what `by_chat` holds for it."""

    def call(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        return by_chat[payload["chat_id"]]

    return call


def bridge_with_chats(scan: Path, tmp_path: Path, answers: tuple[dict[str, Any], ...]) -> Bridge:
    by_chat = {ME + place: answer for place, answer in enumerate(answers)}
    settings = TelegramSettings(chats=frozenset(by_chat), text="full")
    return Bridge(Bot(answering(by_chat)), settings, lambda: Config(repos=(scan,)), tmp_path / "state")


@pytest.mark.parametrize("answers", list(itertools.permutations([BUSY, BAD_REQUEST, GONE[0]])))
def test_of_several_failures_one_that_may_pass_is_the_one_that_counts(
    scan: Path, tmp_path: Path, helper: types.ModuleType, answers: tuple[dict[str, Any], ...]
) -> None:
    """Whichever chat is asked first: while one chat may take the message later, all of it waits."""
    ask(helper, scan)
    bridge = bridge_with_chats(scan, tmp_path, answers)

    with pytest.raises(TelegramError) as caught:
        bridge.notify()

    assert "Too Many Requests" in str(caught.value)
    assert not caught.value.rejected and not caught.value.for_good
    [draft] = bridge.memory.drafts.values()
    assert draft["tries"] == 0 and "since" not in draft


@pytest.mark.parametrize("answers", list(itertools.permutations([BAD_REQUEST, GONE[0]])))
def test_a_message_one_chat_refuses_as_wrong_counts_as_refused_beside_a_chat_that_is_gone(
    scan: Path, tmp_path: Path, helper: types.ModuleType, answers: tuple[dict[str, Any], ...]
) -> None:
    ask(helper, scan)
    bridge = bridge_with_chats(scan, tmp_path, answers)

    assert bridge.notify() == 0

    [draft] = bridge.memory.drafts.values()
    assert draft["tries"] == 1 and "since" not in draft


@pytest.mark.parametrize("answer", GONE, ids=["blocked", "not found"])
def test_a_chat_that_is_gone_is_waited_for_and_not_counted_as_a_refusal(
    scan: Path, tmp_path: Path, helper: types.ModuleType, answer: dict[str, Any]
) -> None:
    ask(helper, scan)
    bridge = bridge_with_chats(scan, tmp_path, (answer,))

    assert bridge.notify() == 0

    [draft] = bridge.memory.drafts.values()
    assert draft["tries"] == 0 and "since" in draft


def test_with_no_chat_on_the_list_nothing_counts_as_told(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    listed = bridge.settings
    bridge.settings = TelegramSettings()

    assert bridge.notify() == 0
    bridge.settings = listed

    assert bridge.notify() == 1


def test_a_label_the_service_would_refuse_is_cut_or_left_out(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    options = [
        {"id": "long", "label": "Per seat " * 40},
        {"id": "bare", "label": "  "},
        {"id": "", "label": ""},
    ]
    helper.emit("scan", "question", {"round": 2, "id": "price", "text": "How?", "options": options}, scan)
    bridge_for(scan, tmp_path, fake).notify()

    labels = [row[0]["text"] for row in fake.sent[0]["reply_markup"]["inline_keyboard"]]
    assert len(labels) == 3 and labels[1:] == ["bare", "Stop after this round"]
    assert labels[0].startswith("Per seat Per seat") and len(labels[0]) == MAX_LABEL
    assert all(
        1 <= len(row[0]["callback_data"].encode()) <= 64
        for row in fake.sent[0]["reply_markup"]["inline_keyboard"]
    )


@pytest.mark.parametrize(
    ("choices", "said"),
    [(8, None), (9, "1 more choice is on the board."), (11, "3 more choices are on the board.")],
)
def test_a_question_with_more_choices_than_buttons_says_how_many_are_left_out(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram, choices: int, said: str | None
) -> None:
    options = [{"id": f"c{number}", "label": f"Choice {number}"} for number in range(1, choices + 1)]
    helper.emit("scan", "question", {"round": 2, "id": "which", "text": "Which?", "options": options}, scan)
    bridge_for(scan, tmp_path, fake).notify()

    labels = [row[0]["text"] for row in fake.sent[0]["reply_markup"]["inline_keyboard"]]
    assert labels == [*(f"Choice {number}" for number in range(1, 9)), "Stop after this round"]
    lines = fake.sent[0]["text"].splitlines()
    assert lines[3] == "Which?"
    assert (lines[4] if said else None) == said and "more choice" not in "".join(lines[5:])


def test_minimal_text_does_not_count_the_choices_it_leaves_out(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    options = [{"id": f"c{number}", "label": f"Choice {number}"} for number in range(1, 12)]
    helper.emit("scan", "question", {"round": 2, "id": "which", "text": "Which?", "options": options}, scan)
    bridge_for(scan, tmp_path, fake, text="minimal").notify()

    assert "choice" not in fake.sent[0]["text"]


def test_a_message_is_cut_to_what_the_service_takes_counted_as_it_counts() -> None:
    sent: list[dict[str, Any]] = []

    def take(method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        sent.append(payload)
        return {"ok": True, "result": {"message_id": 1}}

    Bot(take).send(ME, "😀" * 3000)
    Bot(take).send(ME, "a" * 5000)

    assert [len(payload["text"].encode("utf-16-le")) // 2 for payload in sent] == [4096, 4096]


def test_a_long_last_line_keeps_the_link(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.write(scan, "step_finished", {"round": 2, "step": "build", "label": "x" * 9000})
    clock.pass_(60)
    bridge.notify()

    assert len(fake.sent[0]["text"]) <= 4096
    assert fake.sent[0]["text"].endswith("https://box.example.ts.net/loop/some-repo/scan")


# ---- several questions at once ----


def ask_two(helper: types.ModuleType, scan: Path) -> None:
    ask(helper, scan)
    time.sleep(0.002)
    helper.emit("scan", "question", {"round": 2, "id": "who", "text": "Who reads it?"}, scan)
    time.sleep(0.002)
    options = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]
    helper.emit("scan", "question", {"round": 2, "id": "ship", "text": "Ship it?", "options": options}, scan)


def test_every_open_question_of_a_loop_gets_its_message(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask_two(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.notify() == 3
    assert bridge.notify() == 0
    assert [message["text"].splitlines()[3] for message in fake.sent] == [
        "Per seat or per site?",
        "Who reads it?",
        "Ship it?",
    ]


def test_a_question_that_is_not_the_first_can_be_answered_from_its_message(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask_two(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    yes = buttons_of(fake.sent[2])[0]

    fake.press(ME, yes)
    fake.say(ME, "The board of directors", reply_to=3)  # the second message
    bridge.poll()

    replies = [(entry.question, entry.choice, entry.text) for entry in store.read_inbox(scan, "scan")[0]]
    assert replies == [("ship", "yes", "Yes"), ("who", None, "The board of directors")]
    [view] = bridge.views()
    assert view.state is not None and [question.id for question in view.state.questions] == ["price"]
    assert bridge.notify() == 0  # the one still open was told already


# ---- a question the loop gave no id ----


def test_a_reply_to_a_question_without_an_id_is_sent(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Who reads it?"}, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    assert "Reply to this message to answer." in fake.sent[0]["text"]

    fake.say(ME, "The board of directors", reply_to=fake.next_id)
    bridge.poll()

    [entry] = store.read_inbox(scan, "scan")[0]
    assert (entry.kind, entry.text, entry.question) == ("reply", "The board of directors", None)
    assert fake.sent[-1]["text"] == "Sent. The loop reads it at its next round."
    assert bridge.notify() == 0


def test_the_choices_of_a_question_without_an_id_are_buttons_that_answer_it(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Per seat or per site?", "options": OPTIONS}, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()

    fake.press(ME, buttons_of(fake.sent[0])[1])
    bridge.poll()

    [entry] = store.read_inbox(scan, "scan")[0]
    assert (entry.text, entry.question, entry.choice) == ("Per site", None, "site")


def test_a_reply_to_a_question_without_an_id_waits_while_another_is_shown_first(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    """A reply that names no question answers the one shown first: it must not close the wrong one."""
    helper.emit("scan", "question", {"round": 2, "text": "Who reads it?"}, scan)
    time.sleep(0.002)
    helper.emit("scan", "question", {"round": 2, "id": "price", "text": "Price?", "blocks": True}, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    unnamed = next(n + 2 for n, message in enumerate(fake.sent) if "Who reads it?" in message["text"])

    fake.say(ME, "The board of directors", reply_to=unnamed)
    bridge.poll()

    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.sent[-1]["text"] == (
        "Not sent: the loop shows another question first. Answer that one, then reply here again."
    )


def test_a_step_that_needs_the_person_is_told_beside_a_question_told_before(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    ask(helper, scan)  # asked in passing; the loop goes on
    bridge = bridge_for(scan, tmp_path, fake)
    assert bridge.notify() == 1
    error = {"kind": "needs_person", "text": "Log in to the data portal again."}
    helper.emit(
        "scan", "step_finished", {"round": 2, "step": "build", "status": "failed", "error": error}, scan
    )

    assert [bridge.notify(), bridge.notify()] == [1, 0]

    lines = fake.sent[1]["text"].splitlines()
    assert lines[:4] == [
        "Market scan asks you something",
        "some-repo · round 2",
        "",
        "build: Log in to the data portal again.",
    ]
    # A reply in words answers the question shown first, so this message invites none.
    assert "Reply to this message to answer." not in lines
    fake.say(ME, "Done", reply_to=fake.next_id)
    bridge.poll()
    assert fake.sent[-1]["text"] == "Not sent: that message takes no reply. Open the board to answer."
    assert store.read_inbox(scan, "scan") == ([], [])


def test_a_step_that_needs_the_person_with_no_question_open_is_told_once_and_takes_a_reply(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    error = {"kind": "needs_person", "text": "Log in to the data portal again."}
    helper.emit(
        "scan", "step_finished", {"round": 2, "step": "build", "status": "failed", "error": error}, scan
    )
    bridge = bridge_for(scan, tmp_path, fake)

    assert [bridge.notify(), bridge.notify()] == [1, 0]

    assert "Reply to this message to answer." in fake.sent[0]["text"]
    fake.say(ME, "Done", reply_to=fake.next_id)
    bridge.poll()
    assert [entry.text for entry in store.read_inbox(scan, "scan")[0]] == ["Done"]


def test_minimal_text_does_not_invite_a_reply(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "text": "Who reads it?"}, scan)
    bridge = bridge_for(scan, tmp_path, fake, text="minimal")
    bridge.notify()

    fake.say(ME, "The board of directors", reply_to=fake.next_id)
    bridge.poll()

    assert "Reply" not in fake.sent[0]["text"]
    assert store.read_inbox(scan, "scan") == ([], [])
    assert fake.sent[-1]["text"] == "Not sent: that message takes no reply. Open the board to answer."
    fake.say(ME, "hello")
    bridge.poll()
    assert fake.sent[-1]["text"] == "Send /status for every loop."


# ---- the first run ----


def test_the_first_run_does_not_tell_what_went_silent_before_it(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram, clock: Clock
) -> None:
    clock.pass_(60)  # silent for an hour when the bridge first runs
    bridge = bridge_for(scan, tmp_path, fake)

    assert bridge.notify() == 0
    assert bridge.notify() == 0
    clock.write(scan, "round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."})
    assert bridge.notify() == 1  # what happens from then on is told
    assert fake.sent[0]["text"].splitlines()[0] == "Market scan failed"


def test_the_first_run_tells_the_questions_open_right_now(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram, clock: Clock
) -> None:
    ask(helper, scan)
    clock.pass_(60)  # the loop went silent with its question open: it waits

    assert bridge_for(scan, tmp_path, fake).notify() == 1
    assert fake.sent[0]["text"].splitlines()[0] == "Market scan needs your answer"


# ---- a question with a deadline ----


def ask_with_a_deadline(clock: Clock, scan: Path) -> datetime:
    """A blocking question the loop waits ten minutes for, then goes on with "Per seat"."""
    asked = clock.now()
    fields = {"round": 2, "id": "price", "text": "Per seat or per site?", "options": OPTIONS}
    clock.write(scan, "question", {**fields, "blocks": True, "timeout_s": 600, "default": "seat"})
    return asked + timedelta(seconds=600)


def test_the_message_shows_the_deadline_and_the_default(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    due = ask_with_a_deadline(clock, scan)
    bridge_for(scan, tmp_path, fake).notify()

    assert (
        f"Without an answer by {due:%Y-%m-%d %H:%M} UTC the loop goes on with: Per seat"
        in fake.sent[0]["text"]
    )


def test_minimal_text_shows_the_deadline_without_the_default(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    due = ask_with_a_deadline(clock, scan)
    bridge_for(scan, tmp_path, fake, text="minimal").notify()

    assert f"Without an answer by {due:%Y-%m-%d %H:%M} UTC the loop goes on." in fake.sent[0]["text"]
    assert "Per seat" not in fake.sent[0]["text"]


def test_a_question_that_ran_out_to_its_default_is_said_once(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    due = ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(9)
    bridge.notify()
    assert len(fake.sent) == 1

    clock.pass_(2)
    bridge.notify()
    bridge.notify()
    again = bridge_for(scan, tmp_path, fake)  # after a restart too
    again.notify()

    assert [message["text"] for message in fake.sent[1:]] == [
        f"Market scan: no answer came by {due:%Y-%m-%d %H:%M} UTC. The loop goes on with: Per seat\n"
        "some-repo · round 2\n\nhttps://box.example.ts.net/loop/some-repo/scan"
    ]
    assert "reply_markup" not in fake.sent[1]


def test_a_paused_loops_question_is_not_said_to_have_run_out_until_its_moved_deadline(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    """The time a loop stands paused does not count toward a question's timeout, in a chat as on the pages."""
    due = ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(1)
    pause = store.append_inbox(scan, "scan", "pause", keys=board_keys()).id
    clock.write(scan, "inbox_read", {"ids": [pause]})

    clock.pass_(20)  # twice the ten minutes, nineteen of them paused
    bridge.notify()
    assert not [message for message in fake.sent if "no answer came" in message["text"]]

    resume = store.append_inbox(scan, "scan", "resume", keys=board_keys()).id
    clock.write(scan, "inbox_read", {"ids": [resume]})
    clock.pass_(8)  # one minute ran before the pause, nine are left after it
    bridge.notify()
    assert not [message for message in fake.sent if "no answer came" in message["text"]]

    clock.pass_(2)
    bridge.notify()
    bridge.notify()

    (told,) = [message["text"] for message in fake.sent if "no answer came" in message["text"]]
    moved = due + timedelta(minutes=20)
    assert told.startswith(f"Market scan: no answer came by {moved:%Y-%m-%d %H:%M} UTC.")


def test_a_question_answered_before_its_deadline_is_not_said_to_have_run_out(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    fake.press(ME, buttons_of(fake.sent[0])[1])
    bridge.poll()
    sent = len(fake.sent)

    clock.pass_(11)
    bridge.notify()

    assert len(fake.sent) == sent
    assert not bridge.memory.deadlines


@pytest.mark.parametrize(
    ("event", "fields"),
    [
        ("round_started", {"round": 3}),
        ("question_closed", {"question": "price", "reason": "superseded"}),
    ],
)
def test_a_question_that_ran_out_is_said_when_the_loop_has_gone_on_since(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock, event: str, fields: dict[str, Any]
) -> None:
    due = ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()

    clock.pass_(11)
    clock.write(scan, event, fields)  # the loop went on before the bridge looked again
    bridge.notify()

    assert [message["text"].splitlines()[0] for message in fake.sent[1:]] == [
        f"Market scan: no answer came by {due:%Y-%m-%d %H:%M} UTC. The loop goes on with: Per seat"
    ]


GOES_ON = ("round_finished", {"round": 2, "verdict": "continue", "summary": "On."})


@pytest.mark.parametrize(
    "written",
    [
        [("round_finished", {"round": 2, "verdict": "done", "summary": "Over."})],
        [("round_finished", {"round": 2, "verdict": "failed", "summary": "Broke."})],
        [GOES_ON, ("loop_stopped", {"stop_reason": "person"})],
        [GOES_ON, ("loop_stopped", {"stop_reason": "round_cap"})],
    ],
    ids=["done", "failed", "stopped", "capped"],
)
def test_a_loop_that_ended_before_the_deadline_is_not_said_to_go_on(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock, written: list[tuple[str, dict[str, Any]]]
) -> None:
    ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(5)
    for event, fields in written:
        clock.write(scan, event, fields)

    clock.pass_(6)
    bridge.notify()

    assert not [message for message in fake.sent if "no answer came" in message["text"]]
    assert not bridge.memory.deadlines


def test_a_reply_after_the_deadline_does_not_count_as_an_answer_in_time(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loopcaptain.protocol.store.now", clock.now)
    due = ask_with_a_deadline(clock, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()

    clock.pass_(11)
    store.append_inbox(scan, "scan", "reply", "Per site", 2, question="price")
    bridge.notify()

    assert [message["text"].splitlines()[0] for message in fake.sent[1:]] == [
        f"Market scan: no answer came by {due:%Y-%m-%d %H:%M} UTC. The loop goes on with: Per seat"
    ]


LINK = "https://box.example.ts.net/loop/some-repo/scan"


def units(text: str) -> int:
    """How long the service counts a text: in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def test_a_long_question_with_a_long_default_keeps_the_deadline_and_the_link(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    fields = {"round": 2, "id": "price", "text": "q" * 3000, "blocks": True, "timeout_s": 600}
    clock.write(scan, "question", {**fields, "default": "d" * 3000})
    bridge_for(scan, tmp_path, fake).notify()

    text = fake.sent[0]["text"]
    assert units(text) <= 4096
    assert "q…\nReply to this message to answer.\n\nWithout an answer by " in text
    assert " UTC the loop goes on with: ddd" in text and text.endswith(f"d…\n\n{LINK}")
    assert text.count("q") > 1900 and text.count("d") > 1900  # each its half
    assert units(text) > 4000  # the room is used, not given away


def test_a_question_in_characters_that_count_double_keeps_the_link(
    scan: Path, tmp_path: Path, helper: types.ModuleType, fake: FakeTelegram
) -> None:
    helper.emit("scan", "question", {"round": 2, "id": "long", "text": "😀" * 2500}, scan)
    bridge_for(scan, tmp_path, fake).notify()

    text = fake.sent[0]["text"]
    assert 4090 <= units(text) <= 4096
    assert text.endswith(f"😀…\nReply to this message to answer.\n\n{LINK}")


def test_a_short_default_leaves_its_room_to_the_question(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    fields = {"round": 2, "id": "price", "text": "q" * 9000, "blocks": True, "timeout_s": 600}
    clock.write(scan, "question", {**fields, "default": "Per seat"})
    bridge_for(scan, tmp_path, fake).notify()

    text = fake.sent[0]["text"]
    assert 4090 <= units(text) <= 4096
    assert text.endswith(f" UTC the loop goes on with: Per seat\n\n{LINK}")


def test_the_notice_of_a_question_that_ran_out_keeps_the_link_after_a_long_default(
    scan: Path, tmp_path: Path, fake: FakeTelegram, clock: Clock
) -> None:
    fields = {"round": 2, "id": "price", "text": "How?", "blocks": True, "timeout_s": 600}
    clock.write(scan, "question", {**fields, "default": "😀" * 2500})
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.notify()
    clock.pass_(11)
    bridge.notify()

    text = fake.sent[1]["text"]
    assert 4090 <= units(text) <= 4096
    assert text.endswith(f"😀…\nsome-repo · round 2\n\n{LINK}")


# ---- pairing ----


def test_pairing_names_who_sent_the_code_in_letters_a_terminal_can_show(
    scan: Path, tmp_path: Path, fake: FakeTelegram
) -> None:
    sender = {"id": ME, "first_name": "Ada\x1b[2J", "last_name": "L" * 200, "username": "ada\n"}
    fake.say(ME, "abc123", sender=sender)

    found = bridge_for(scan, tmp_path, fake).pair("abc123", wait_s=0)

    assert found.chat == ME
    assert found.name.startswith("Ada[2J LLLL") and found.name.endswith("(@ada)")
    assert found.name.isprintable() and len(found.name) <= 80


def pairing_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeTelegram, typed: str
) -> tuple[int, Path]:
    """`loopcaptain telegram --pair` against the fake, with `typed` at the terminal."""
    from loopcaptain.cli import main

    config = tmp_path / "config.yaml"
    config.write_text("repos: []\n", encoding="utf-8")
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(config))
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "kept"))
    monkeypatch.setenv("LOOPCAPTAIN_TELEGRAM_TOKEN", "not-a-token")
    monkeypatch.setattr("loopcaptain.notify.telegram.https_transport", lambda token: fake)
    monkeypatch.setattr("secrets.token_hex", lambda size: "c0de")
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    fake.say(ME, "c0de", sender={"id": ME, "first_name": "Ada", "username": "ada"})
    return main(["telegram", "--pair"]), config


def test_pairing_shows_the_sender_and_adds_the_chat_only_after_a_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fake: FakeTelegram
) -> None:
    code, config = pairing_command(tmp_path, monkeypatch, fake, "yes\n")

    out = capsys.readouterr().out
    assert code == 0
    assert f"the code came from Ada (@ada), chat id {ME}" in out
    assert load_settings(config).chats == frozenset({ME})
    assert [message["text"] for message in fake.sent] == ["Paired. This chat now hears from your loops."]


@pytest.mark.parametrize("typed", ["no\n", "\n", ""])
def test_pairing_adds_nothing_without_a_yes_at_the_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake: FakeTelegram,
    typed: str,
) -> None:
    code, config = pairing_command(tmp_path, monkeypatch, fake, typed)

    assert code == 1
    assert "was not added" in capsys.readouterr().err
    assert load_settings(config).chats == frozenset()
    assert fake.sent == []


COMMENTED = """\
# my board
roots:
  - ~/projects   # everything I work on
telegram:   # the bot
  text: full
  chats: [7]   # me
hidden: []
"""


def test_pairing_keeps_the_comments_and_the_mode_of_the_config(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(COMMENTED, encoding="utf-8")
    path.chmod(0o600)

    add_chat(path, ME)

    assert path.read_text(encoding="utf-8") == COMMENTED.replace("chats: [7]", f"chats: [7, {ME}]")
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_settings(path).chats == frozenset({7, ME})


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("# mine\nrepos: []\n", f"# mine\nrepos: []\ntelegram:\n  chats: [{ME}]\n"),
        (
            "telegram:\n    text: full  # all of it\n",
            f"telegram:\n    chats: [{ME}]\n    text: full  # all of it\n",
        ),
        ("telegram:\n  chats: []\n", f"telegram:\n  chats: [{ME}]\n"),
    ],
)
def test_pairing_writes_the_first_chat_where_a_person_would(tmp_path: Path, before: str, after: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(before, encoding="utf-8")

    add_chat(path, ME)

    assert path.read_text(encoding="utf-8") == after


def test_pairing_a_list_written_one_chat_a_line_still_adds_the_chat(tmp_path: Path) -> None:
    """Written anew, without its comments: the edit knows a list on one line only."""
    path = tmp_path / "config.yaml"
    path.write_text("telegram:\n  chats:\n    - 7  # me\n  text: full\n", encoding="utf-8")
    path.chmod(0o640)

    add_chat(path, ME)

    assert load_settings(path) == TelegramSettings(chats=frozenset({7, ME}), text="full")
    assert path.stat().st_mode & 0o777 == 0o640


def test_pairing_a_chat_that_is_listed_leaves_the_file_alone(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(COMMENTED, encoding="utf-8")
    before = path.stat().st_mtime_ns

    add_chat(path, 7)

    assert path.read_text(encoding="utf-8") == COMMENTED and path.stat().st_mtime_ns == before


# ---- what the texts promise ----

ROOT = Path(__file__).resolve().parents[1]


def words_of(name: str) -> str:
    return " ".join((ROOT / name).read_text(encoding="utf-8").split())


def test_the_security_text_says_what_the_bridge_holds_and_what_minimal_still_carries() -> None:
    text = words_of("SECURITY.md")

    assert "which the board reads and, when it is run, the Telegram bridge" in text
    assert "the bridge process holds the board's signing key material" in text
    assert "whoever writes those files chooses these words" in text
    assert "nothing is sent to Telegram unless `loopcaptain telegram` is run" in text
    assert "The section is read from the person's own config only, as `notify:` is" in text
    assert "A chat taken off `telegram.chats` is told and heard no longer within one pass" in text
    assert "While the config cannot be read, the bridge sends and accepts nothing" in text


def test_the_questions_page_does_not_say_nothing_ever_leaves() -> None:
    text = words_of("docs/faq.md")

    assert "Not unless you turn that on." in text
    assert "sends nothing anywhere by itself" in text
    assert "`loopcaptain telegram`, a separate command you run with a bot of your own, tells" in text


# ---- the token ----

TOKEN = "123456789:AAH-not-a-real-token_x"


def failing_openers() -> list[tuple[str, Any]]:
    """Ways the real HTTPS call can fail, each with the request's address, token included, in its text."""

    def raising(error: Callable[[str], BaseException]) -> Any:
        def urlopen(request: urllib.request.Request, timeout: float) -> Any:
            raise error(request.full_url)

        return urlopen

    def http_error(body: Callable[[str], bytes]) -> Any:
        def urlopen(request: urllib.request.Request, timeout: float) -> Any:
            url = request.full_url
            raise urllib.error.HTTPError(url, 404, f"Not Found: {url}", Message(), io.BytesIO(body(url)))

        return urlopen

    class Answer(io.BytesIO):
        def __enter__(self) -> Answer:
            return self

    def not_json(request: urllib.request.Request, timeout: float) -> Any:
        return Answer(f"<html>{request.full_url}</html>".encode())

    return [
        ("no network", raising(lambda url: urllib.error.URLError(f"cannot reach {url}"))),
        ("a broken line", raising(lambda url: http.client.RemoteDisconnected(url))),
        ("an address refused", raising(lambda url: http.client.InvalidURL(url))),
        ("a timeout", raising(lambda url: TimeoutError(url))),
        ("a refused socket", raising(lambda url: ConnectionRefusedError(111, url))),
        ("a certificate", raising(lambda url: ssl.SSLError(1, url))),
        ("an error page that is no JSON", http_error(lambda url: f"<html>{url}</html>".encode())),
        (
            "an error that quotes the address",
            http_error(lambda url: json.dumps({"ok": False, "description": f"Not Found: {url}"}).encode()),
        ),
        ("an answer that is no JSON", not_json),
    ]


@pytest.mark.parametrize(("name", "urlopen"), failing_openers(), ids=[name for name, _ in failing_openers()])
def test_no_failure_of_the_real_transport_puts_the_token_in_its_text(
    name: str, urlopen: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)  # no call leaves this machine
    bot = Bot(https_transport(TOKEN))

    with caplog.at_level("DEBUG"), pytest.raises(TelegramError) as caught:
        bot.send(ME, "hello")

    shown = "".join(traceback.format_exception(caught.value))
    for text in (str(caught.value), repr(caught.value), shown, caplog.text):
        assert TOKEN not in text and "AAH-not-a-real" not in text, name
    assert str(caught.value).startswith("sendMessage: ")


def test_the_bridge_logs_no_token_when_every_call_fails(
    scan: Path,
    tmp_path: Path,
    helper: types.ModuleType,
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        raise urllib.error.URLError(f"cannot reach {request.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("loopcaptain.notify.bridge.time.sleep", lambda seconds: None)
    ask(helper, scan)
    bridge = bridge_for(scan, tmp_path, fake)
    bridge.bot = Bot(https_transport(TOKEN))

    with caplog.at_level("DEBUG"):
        bridge.run(rounds=2)

    assert "trying again" in caplog.text and TOKEN not in caplog.text
    assert TOKEN not in (tmp_path / "state" / "telegram.json").read_text(encoding="utf-8")


def test_a_started_loop_is_not_handed_the_token(
    scan: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start runs a command a repository declares: it gets the board's few variables and no secret."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    seen = tmp_path / "seen.txt"
    manifest = store.read_manifest(scan, "scan")
    command = (
        f"{sys.executable} -c \"import os, json; open(r'{seen}', 'w').write(json.dumps(dict(os.environ)))\""
    )
    [repo] = find_repos(Config(repos=(scan,)))
    runner = Runner(tmp_path / "state")

    runner.start(repo, manifest.model_copy(update={"commands": {"start": command}}))
    runner.children.popitem()[1].wait(timeout=20)

    handed = json.loads(seen.read_text(encoding="utf-8"))
    assert TOKEN_ENV not in handed and TOKEN not in " ".join(handed.values())
    assert TOKEN_ENV not in steer.minimal_env()


@pytest.mark.parametrize("said", ["wrong", "abc12", "xabc123x", "ABC123", ""])
def test_a_wrong_pairing_code_from_a_private_chat_is_refused(
    scan: Path, tmp_path: Path, fake: FakeTelegram, said: str
) -> None:
    fake.say(ME, said, sender={"id": ME, "first_name": "Ada"})

    with pytest.raises(StoreError, match="no chat sent the code"):
        bridge_for(scan, tmp_path, fake).pair("abc123", wait_s=0)
    assert fake.sent == []
