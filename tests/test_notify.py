"""The `notify:` address: off until set, one message per thing that happened, nothing it sends named.

No test here leaves the machine: the sender is a recorder or the connection is a stand-in, and
the tests that send for real send to receivers of their own on 127.0.0.1.
"""

from __future__ import annotations

import http.server
import json
import logging
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from loopcaptain.board import notify
from loopcaptain.board.discover import LoopView, Repo, load_loop, parse_config
from loopcaptain.board.notify import Notifier, NotifyError, Settings
from loopcaptain.cli import main as cli_main
from loopcaptain.protocol import store
from loopcaptain.protocol.signing import board_keys

from .conftest import STEPS

ADDRESS = "https://push.example.invalid/a-secret-topic?auth=tk_hidden"
BASE = "http://127.0.0.1:8484"
START = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def write(repo: Path, event: str, at: datetime, loop: str = "scan", **fields: Any) -> None:
    """One event line stamped `at`, as a loop would have written it then."""
    line = {"ts": at.isoformat().replace("+00:00", "Z"), "event": event, **fields}
    with (repo / ".loops" / loop / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(line) + "\n")


@pytest.fixture
def quiet(repo: Path, helper: types.ModuleType) -> Path:
    """A repository with one loop, `scan`: round 1 finished at START with `continue`, nothing open."""
    helper.register("scan", {"title": "Market scan", "steps": STEPS}, repo)
    write(repo, "round_started", START - timedelta(minutes=5), round=1)
    write(repo, "round_finished", START, round=1, verdict="continue", summary="One fact open.")
    return repo


class Bench:
    """A notifier over one repository with a clock that is set by hand and a sender that records."""

    def __init__(self, repo: Path, state: Path, settings: Settings | None = None) -> None:
        self.repo, self.state = repo, state
        self.at = START
        self.sent: list[str] = []
        self.tries: list[str] = []
        self.settings: Settings | None = settings or Settings(ADDRESS)
        self.hidden = False
        self.fail: Callable[[str], NotifyError | None] = lambda text: None
        self.notifier = self.restarted()

    def views(self, at: datetime) -> list[LoopView]:
        found = [
            load_loop(Repo("some-repo", self.repo), loop_id, at=at, keep_later=True)
            for loop_id in store.loop_ids(self.repo)
        ]
        return [replace(view, hidden=self.hidden) for view in found]

    def send(self, settings: Settings, text: str) -> None:
        self.tries.append(text)
        problem = self.fail(text)
        if problem is not None:
            raise problem
        self.sent.append(text)

    def restarted(self) -> Notifier:
        """A notifier as a board that starts now would make it: the same state folder, nothing in mind."""
        self.notifier = Notifier(
            self.views,
            lambda: self.settings,
            self.send,
            base=BASE,
            memory=self.state / notify.MEMORY_FILE,
            clock=lambda: self.at,
        )
        return self.notifier

    def later(self, **span: float) -> list[str]:
        """Move the clock on, let one pass run, and give what that pass sent."""
        self.at += timedelta(**span)
        before = len(self.sent)
        self.notifier.pass_once()
        return self.sent[before:]


@pytest.fixture
def bench(quiet: Path, tmp_path: Path) -> Bench:
    return Bench(quiet, tmp_path / "state")


def ask(bench: Bench, text: str = "Which market first?", **fields: Any) -> None:
    write(bench.repo, "question", bench.at, text=text, **fields)


def test_without_the_setting_nothing_is_sent_and_nothing_is_kept(bench: Bench) -> None:
    bench.settings = None
    ask(bench)

    assert bench.later(seconds=1) == [] and bench.tries == []
    assert not bench.state.exists()


def test_a_config_without_notify_gives_no_settings(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("repos: []\n")

    assert notify.read_settings(config) is None and notify.read_settings(None) is None


def test_an_open_question_is_sent_once_with_its_text_options_default_and_deadline(bench: Bench) -> None:
    ask(
        bench,
        id="market",
        blocks=True,
        timeout_s=600,
        options=[{"id": "eu", "label": "Europe"}, {"id": "asia", "label": "Asia"}],
        default="eu",
    )

    (message,) = bench.later(seconds=1)

    lines = message.splitlines()
    assert lines[0] == "Market scan in some-repo asks you"
    assert "Which market first?" in lines[1]
    assert "Europe" in message and "Asia" in message
    assert "Without an answer: Europe, at 12:10 UTC" in message
    assert lines[-1] == f"{BASE}/loop/some-repo/scan"
    assert bench.later(seconds=30) == []


def test_an_answer_that_names_no_question_sends_nothing_more_not_even_at_the_deadline(bench: Bench) -> None:
    bench.at = datetime.now(UTC) - timedelta(seconds=5)  # the answer below is stamped by the real clock
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1

    store.append_inbox(bench.repo, "scan", "reply", "Asia", 1, keys=board_keys())

    # Without the answer the question would read as run out once its ten minutes are over.
    assert bench.later(minutes=11) == [] and bench.later(minutes=1) == []


@pytest.mark.parametrize("looked_at_in_between", [True, False])
def test_one_answer_settles_one_question_and_the_other_still_reads_as_run_out(
    bench: Bench, looked_at_in_between: bool
) -> None:
    bench.at = datetime.now(UTC) - timedelta(seconds=5)
    ask(bench, "Which market first?", id="market", blocks=True, timeout_s=600, default="Europe")
    ask(bench, "Keep the old numbers?", id="numbers", blocks=True, timeout_s=600, default="yes")
    assert len(bench.later(seconds=1)) == 2

    # It names neither: it answers the one the board showed, the first that blocks.
    store.append_inbox(bench.repo, "scan", "reply", "Asia", 1, keys=board_keys())
    if looked_at_in_between:
        assert bench.later(seconds=30) == []

    (ran_out,) = bench.later(minutes=11)
    assert ran_out.splitlines()[:3] == [
        "Market scan in some-repo went on without your answer",
        "Keep the old numbers?",
        "It took: yes",
    ]


def test_every_open_question_of_a_loop_gets_its_message(bench: Bench) -> None:
    ask(bench, "Which market first?", id="market")
    ask(bench, "Keep the old numbers?", id="numbers")

    sent = bench.later(seconds=1)

    assert len(sent) == 2
    assert "Which market first?" in sent[0] and "Keep the old numbers?" in sent[1]


def test_a_question_asked_again_under_its_id_is_sent_again(bench: Bench) -> None:
    ask(bench, id="market")
    assert len(bench.later(seconds=1)) == 1
    write(bench.repo, "question_closed", bench.at, question="market", reason="withdrawn")
    assert bench.later(seconds=20) == []

    ask(bench, id="market")

    assert len(bench.later(seconds=1)) == 1


def test_a_board_that_starts_says_nothing_of_what_had_already_happened(bench: Bench) -> None:
    write(bench.repo, "round_started", START, round=2)
    write(bench.repo, "round_finished", START, round=2, verdict="failed", summary="The build broke.")

    assert bench.later(seconds=1) == [] and bench.later(minutes=1) == []


def test_a_question_open_when_the_board_starts_is_sent(bench: Bench) -> None:
    ask(bench)
    write(bench.repo, "round_started", START, round=2)
    write(bench.repo, "round_finished", START, round=2, verdict="failed")

    sent = bench.later(seconds=1)

    assert len(sent) == 1 and "asks you" in sent[0]


def test_a_round_that_fails_is_sent_once_with_its_summary(bench: Bench) -> None:
    bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="failed", summary="The build broke.")

    (message,) = bench.later(seconds=1)

    assert message.splitlines()[0] == "Market scan in some-repo failed in round 2"
    assert "The build broke." in message and message.endswith("/loop/some-repo/scan")
    assert bench.later(minutes=5) == []


def test_a_loop_that_goes_quiet_is_sent_once_per_round_however_often_it_flips(bench: Bench) -> None:
    bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    assert bench.later(minutes=1) == []

    (message,) = bench.later(hours=1)
    assert message.splitlines()[0] == "Market scan in some-repo went quiet in round 2 (stalled)"

    write(bench.repo, "step_started", bench.at, round=2, step="plan")
    assert bench.later(seconds=1) == []
    assert bench.later(hours=1) == []  # stalled again in the same round

    write(bench.repo, "round_finished", bench.at, round=2, verdict="continue")
    write(bench.repo, "round_started", bench.at, round=3)
    bench.later(seconds=1)
    assert len(bench.later(hours=1)) == 1  # a new round that stalls is news


def test_a_cap_a_stop_short_and_the_end_are_each_sent(bench: Bench) -> None:
    bench.later(seconds=1)

    write(bench.repo, "loop_stopped", bench.at, stop_reason="round_cap")
    (capped,) = bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="stopped", stop_reason="no_progress")
    (short,) = bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=3)
    write(bench.repo, "round_finished", bench.at, round=3, verdict="done", summary="All sourced.")
    (done,) = bench.later(seconds=1)

    assert capped.splitlines()[0] == "Market scan in some-repo reached a cap: round cap"
    assert short.splitlines()[0] == "Market scan in some-repo stopped short of its goal: no progress"
    assert done.splitlines()[0] == "Market scan in some-repo is done after 3 rounds"
    assert "All sourced." in done


def test_the_persons_own_stop_is_not_sent(bench: Bench) -> None:
    bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="stopped", stop_reason="person")
    assert bench.later(seconds=1) == []

    write(bench.repo, "round_started", bench.at, round=3)
    bench.later(seconds=1)
    store.append_inbox(bench.repo, "scan", "stop", keys=board_keys())
    bench.at = datetime.now(UTC)
    write(bench.repo, "round_finished", bench.at, round=3, verdict="stopped")

    assert bench.later(seconds=1) == []


def test_the_end_is_not_sent_where_the_setting_says_so(bench: Bench) -> None:
    bench.settings = Settings(ADDRESS, done=False)
    bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="done")

    assert bench.later(seconds=1) == []


def test_a_question_that_ran_out_to_its_default_is_sent_and_an_answered_one_is_not(bench: Bench) -> None:
    option = [{"id": "eu", "label": "Europe"}]
    ask(bench, id="market", blocks=True, timeout_s=600, options=option, default="eu")
    assert len(bench.later(seconds=1)) == 1

    (ran_out,) = bench.later(minutes=11)

    assert ran_out.splitlines()[0] == "Market scan in some-repo went on without your answer"
    assert "Which market first?" in ran_out and "It took: Europe" in ran_out
    assert bench.later(minutes=1) == []


@pytest.mark.parametrize(
    ("reason", "told"),
    [("withdrawn", 0), ("answered", 0), ("superseded", 1)],
)
def test_a_question_the_loop_closed_before_its_deadline_did_not_run_out_unless_it_says_so(
    bench: Bench, reason: str, told: int
) -> None:
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1

    # Closed a minute before the deadline; the next look comes only after it.
    write(bench.repo, "question_closed", START + timedelta(minutes=9), question="market", reason=reason)

    sent = bench.later(minutes=11)
    assert len(sent) == told and all("went on without your answer" in text for text in sent)
    assert bench.later(minutes=1) == []


def test_a_question_closed_only_after_its_deadline_still_reads_as_run_out(bench: Bench) -> None:
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1
    write(bench.repo, "question_closed", START + timedelta(minutes=10, seconds=30), question="market")

    (ran_out,) = bench.later(minutes=11)

    assert "went on without your answer" in ran_out


def test_an_earlier_asking_that_was_withdrawn_does_not_hide_a_later_one_that_ran_out(bench: Bench) -> None:
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1
    write(bench.repo, "question_closed", bench.at, question="market", reason="withdrawn")
    assert bench.later(seconds=1) == []
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1

    (ran_out,) = bench.later(minutes=11)

    assert "went on without your answer" in ran_out


def test_a_paused_loops_question_does_not_run_out_before_the_loop_goes_on_and_waits_its_time(
    bench: Bench,
) -> None:
    """The wait for an answer stands still while the loop is paused, here as on the pages."""
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1
    pause = store.append_inbox(bench.repo, "scan", "pause", keys=board_keys()).id
    write(bench.repo, "inbox_read", START + timedelta(minutes=1), ids=[pause])

    assert bench.later(minutes=20) == []  # twice the ten minutes, nineteen of them paused

    resume = store.append_inbox(bench.repo, "scan", "resume", keys=board_keys()).id
    write(bench.repo, "inbox_read", START + timedelta(minutes=20), ids=[resume])

    assert bench.later(minutes=8) == []  # one minute ran before the pause, nine are left after it
    (ran_out,) = bench.later(minutes=2)
    assert "went on without your answer" in ran_out


def test_a_question_answered_in_time_does_not_read_as_run_out(bench: Bench) -> None:
    bench.at = datetime.now(UTC) - timedelta(seconds=5)  # the answer below is stamped by the real clock
    ask(bench, id="market", blocks=True, timeout_s=600, default="Europe")
    assert len(bench.later(seconds=1)) == 1
    store.append_inbox(bench.repo, "scan", "reply", "Asia", 1, keys=board_keys(), question="market")

    assert bench.later(minutes=11) == []


def test_a_hidden_loop_sends_nothing(bench: Bench) -> None:
    bench.hidden = True
    ask(bench)
    bench.later(seconds=1)
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="failed")

    assert bench.later(seconds=1) == [] and bench.tries == []

    # Shown again: its open question is still the person's to answer, its old failure is no news.
    bench.hidden = False
    sent = bench.later(seconds=1)
    assert len(sent) == 1 and "asks you" in sent[0]


def test_a_loop_that_stalled_weeks_ago_sends_nothing(bench: Bench) -> None:
    write(bench.repo, "round_started", START, round=2)
    bench.later(seconds=1)

    assert bench.later(days=20) == []


def test_a_loop_first_seen_while_the_board_runs_is_not_reported_for_its_past(
    bench: Bench, helper: types.ModuleType
) -> None:
    bench.later(seconds=1)
    helper.register("older", {"title": "Older", "steps": STEPS}, bench.repo)
    write(bench.repo, "round_started", START, loop="older", round=1)
    write(bench.repo, "round_finished", START, loop="older", round=1, verdict="failed")

    assert bench.later(seconds=1) == []


def test_one_send_that_fails_does_not_hold_back_the_next(bench: Bench) -> None:
    bench.fail = lambda text: NotifyError("timed out") if "market" in text else None
    ask(bench, "Which market first?", id="market")
    ask(bench, "Keep the old numbers?", id="numbers")

    sent = bench.later(seconds=1)

    assert len(sent) == 1 and "numbers" in sent[0]


def test_a_failed_send_is_tried_again_later_and_then_arrives_once(bench: Bench) -> None:
    bench.fail = lambda text: NotifyError("timed out")
    ask(bench)
    assert bench.later(seconds=1) == [] and len(bench.tries) == 1
    assert bench.later(seconds=1) == [] and len(bench.tries) == 1  # not before its wait is over

    bench.fail = lambda text: None

    assert len(bench.later(seconds=notify.BACKOFF_S[0])) == 1
    assert bench.later(minutes=10) == []


def waiting_for_another_try(bench: Bench) -> None:
    """A question, `market`, whose message did not arrive and waits for its next try; the
    receiver takes messages again. Dated by the real clock, as an answer from the board is."""
    bench.at = datetime.now(UTC) - timedelta(seconds=5)
    bench.fail = lambda text: NotifyError("timed out")
    ask(bench, id="market", blocks=True)
    assert bench.later(seconds=1) == [] and len(bench.tries) == 1
    bench.fail = lambda text: None


def test_a_message_waiting_for_another_try_is_not_sent_once_its_question_is_answered(bench: Bench) -> None:
    waiting_for_another_try(bench)
    store.append_inbox(bench.repo, "scan", "reply", "Europe", 1, keys=board_keys(), question="market")

    assert bench.later(seconds=notify.BACKOFF_S[0] + 5) == [] and bench.later(hours=1) == []
    assert len(bench.tries) == 1


def test_a_message_waiting_for_another_try_is_not_sent_once_its_question_is_withdrawn(bench: Bench) -> None:
    waiting_for_another_try(bench)
    write(bench.repo, "question_closed", bench.at, question="market", reason="withdrawn")

    assert bench.later(seconds=notify.BACKOFF_S[0]) == [] and bench.later(hours=1) == []
    assert len(bench.tries) == 1


def test_a_message_waiting_for_another_try_is_not_sent_once_its_loop_is_hidden(bench: Bench) -> None:
    waiting_for_another_try(bench)
    bench.hidden = True

    assert bench.later(seconds=notify.BACKOFF_S[0]) == [] and len(bench.tries) == 1

    # Shown again, the question is still the person's to answer.
    bench.hidden = False
    assert len(bench.later(seconds=1)) == 1


def test_a_message_waiting_for_another_try_is_put_into_words_as_the_setting_says_then(bench: Bench) -> None:
    waiting_for_another_try(bench)
    bench.settings = Settings(ADDRESS, text="minimal")

    (message,) = bench.later(seconds=notify.BACKOFF_S[0])

    assert message.splitlines() == ["scan in some-repo asks you", f"{BASE}/loop/some-repo/scan"]


def test_an_end_waiting_for_another_try_is_not_sent_once_the_setting_leaves_ends_out(bench: Bench) -> None:
    bench.later(seconds=1)
    bench.fail = lambda text: NotifyError("timed out")
    write(bench.repo, "round_started", bench.at, round=2)
    write(bench.repo, "round_finished", bench.at, round=2, verdict="done")
    assert bench.later(seconds=1) == [] and len(bench.tries) == 1
    bench.fail = lambda text: None
    bench.settings = Settings(ADDRESS, done=False)

    assert bench.later(seconds=notify.BACKOFF_S[0]) == [] and len(bench.tries) == 1


def test_a_loop_with_many_questions_pushes_out_its_own_oldest_and_no_other_loops(
    bench: Bench,
    helper: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(notify, "MAX_PENDING", 5)
    monkeypatch.setattr(notify, "MAX_PENDING_PER_LOOP", 3, raising=False)
    helper.register("z-noisy", {"title": "Noisy", "steps": STEPS}, bench.repo)
    ask(bench, id="market")
    for number in range(10):
        write(bench.repo, "question", bench.at, loop="z-noisy", text=f"Noisy {number}?", id=f"q{number}")

    with caplog.at_level(logging.WARNING, logger="loopcaptain.notify"):
        sent = bench.later(seconds=1)

    assert [text.splitlines()[1] for text in sent] == [
        "Which market first?",
        "Noisy 7?",
        "Noisy 8?",
        "Noisy 9?",
    ]
    assert caplog.text.count("too many messages wait") == 7
    assert bench.later(minutes=1) == []

    # What was pushed out was not sent and is not remembered as sent: the next board tells of it.
    bench.restarted()
    assert [text.splitlines()[1] for text in bench.later(seconds=1)] == ["Noisy 4?", "Noisy 5?", "Noisy 6?"]


def test_where_too_many_messages_wait_the_loop_with_the_most_gives_way(
    bench: Bench, helper: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "MAX_PENDING", 4)
    helper.register("z-noisy", {"title": "Noisy", "steps": STEPS}, bench.repo)
    ask(bench, id="market")
    for number in range(4):
        write(bench.repo, "question", bench.at, loop="z-noisy", text=f"Noisy {number}?", id=f"q{number}")

    sent = bench.later(seconds=1)

    assert [text.splitlines()[1] for text in sent] == [
        "Which market first?",
        "Noisy 1?",
        "Noisy 2?",
        "Noisy 3?",
    ]


def test_a_send_that_keeps_failing_is_dropped_and_logged_without_the_address(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.fail = lambda text: NotifyError("timed out")
    ask(bench)

    with caplog.at_level(logging.WARNING, logger="loopcaptain.notify"):
        for _ in range(len(notify.BACKOFF_S) + 3):
            bench.later(seconds=max(notify.BACKOFF_S))

    assert len(bench.tries) == len(notify.BACKOFF_S) + 1
    assert "dropped" in caplog.text and "timed out" in caplog.text
    assert "a-secret-topic" not in caplog.text and "tk_hidden" not in caplog.text
    bench.fail = lambda text: None
    assert bench.later(hours=1) == []  # dropped is dropped: the question is not sent a week later


def test_a_send_the_receiver_refuses_is_not_tried_again(bench: Bench) -> None:
    bench.fail = lambda text: NotifyError("the receiver refused it (HTTP 404)", retry=False)
    ask(bench)

    bench.later(seconds=1)
    bench.later(hours=1)

    assert len(bench.tries) == 1


def test_what_was_sent_is_remembered_across_a_restart_in_a_private_bounded_file(bench: Bench) -> None:
    ask(bench)
    assert len(bench.later(seconds=1)) == 1
    memory = bench.state / notify.MEMORY_FILE

    bench.restarted()

    assert bench.later(seconds=1) == []
    assert stat.S_IMODE(memory.stat().st_mode) == 0o600
    assert stat.S_IMODE(bench.state.stat().st_mode) == 0o700
    assert "some-repo" not in memory.read_text() and "market" not in memory.read_text().lower()

    kept = notify.Memory(memory)
    for number in range(notify.MAX_REMEMBERED + 50):
        kept.add(f"key {number}", START + timedelta(seconds=number))
    kept.save()
    assert len(json.loads(memory.read_text())["sent"]) == notify.MAX_REMEMBERED
    again = notify.Memory(memory)
    assert again.has(f"key {notify.MAX_REMEMBERED + 49}") and not again.has("key 0")


def test_a_message_sent_in_a_pass_that_is_cut_short_is_not_sent_again_by_the_next_board(bench: Bench) -> None:
    def fail(text: str) -> NotifyError | None:
        if "numbers" in text:
            raise KeyboardInterrupt  # the board is ended while the second message is on its way
        return None

    bench.fail = fail
    ask(bench, "Which market first?", id="market")
    ask(bench, "Keep the old numbers?", id="numbers")
    with pytest.raises(KeyboardInterrupt):
        bench.later(seconds=1)
    assert len(bench.sent) == 1 and "market" in bench.sent[0]

    bench.fail = lambda text: None
    bench.restarted()

    (late,) = bench.later(seconds=1)
    assert "numbers" in late


def test_two_boards_over_one_state_folder_send_a_thing_once(bench: Bench) -> None:
    first, second = bench.notifier, bench.restarted()
    first.pass_once()
    second.pass_once()
    ask(bench, id="market")
    bench.at += timedelta(seconds=1)

    first.pass_once()
    second.pass_once()
    first.pass_once()

    assert len(bench.sent) == 1


def test_a_message_another_board_sent_meanwhile_is_not_tried_again(bench: Bench) -> None:
    first, second = bench.notifier, bench.restarted()
    bench.fail = lambda text: NotifyError("timed out")
    ask(bench, id="market")
    bench.at += timedelta(seconds=1)
    first.pass_once()
    bench.fail = lambda text: None

    second.pass_once()
    bench.at += timedelta(seconds=notify.BACKOFF_S[0])
    first.pass_once()

    assert len(bench.sent) == 1 and len(bench.tries) == 2 and not first.pending


def test_two_boards_keep_each_others_record_of_what_was_sent(tmp_path: Path) -> None:
    path = tmp_path / "state" / notify.MEMORY_FILE
    one, two = notify.Memory(path), notify.Memory(path)

    one.add("a question", START)
    one.save()
    two.add("a failure", START)
    two.save()

    kept = notify.Memory(path)
    assert kept.has("a question") and kept.has("a failure")


def test_what_the_memory_let_go_is_still_not_sent_again_while_the_board_runs(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "MAX_REMEMBERED", 1)
    ask(bench, id="market")
    write(bench.repo, "round_started", START, round=2)
    write(bench.repo, "round_finished", START, round=2, verdict="failed")
    assert len(bench.later(seconds=1)) == 1  # the question; the failure was there before

    ask(bench, "Keep the old numbers?", id="numbers")

    sent = bench.later(seconds=1) + bench.later(seconds=20) + bench.later(seconds=20)
    assert len(sent) == 1 and "numbers" in sent[0]


def test_a_question_not_yet_delivered_is_sent_by_the_board_that_starts_next(bench: Bench) -> None:
    bench.fail = lambda text: NotifyError("unreachable")
    ask(bench)
    bench.later(seconds=1)
    bench.fail = lambda text: None

    bench.restarted()

    assert len(bench.later(seconds=1)) == 1


def test_a_memory_file_that_cannot_be_read_starts_empty(bench: Bench) -> None:
    bench.state.mkdir()
    (bench.state / notify.MEMORY_FILE).write_text("{not json")
    ask(bench)

    assert len(bench.later(seconds=1)) == 1 and bench.later(seconds=1) == []


def test_the_minimal_text_names_the_loop_and_carries_none_of_its_words(bench: Bench) -> None:
    bench.settings = Settings(ADDRESS, text="minimal")
    ask(bench, options=[{"id": "eu", "label": "Europe"}])

    (message,) = bench.later(seconds=1)

    assert message.splitlines() == ["scan in some-repo asks you", f"{BASE}/loop/some-repo/scan"]


MARKUP = "<!channel> read <https://elsewhere.example.invalid|the report> & tell @everyone or @Here"


def test_the_json_format_sends_a_loops_words_as_no_markup_and_no_mention(bench: Bench) -> None:
    bench.settings = Settings(ADDRESS, format="json")
    ask(bench, MARKUP, options=[{"id": "a", "label": "<@U1> yes"}])

    (message,) = bench.later(seconds=1)

    assert "&lt;!channel&gt; read &lt;https://elsewhere.example.invalid|the report&gt; &amp; tell" in message
    assert "Options: &lt;@U1&gt; yes" in message
    assert "<" not in message and ">" not in message
    assert "@everyone" not in message and "@Here" not in message
    assert "@\u200beveryone or @\u200bHere" in message
    assert len(message) <= notify.MAX_MESSAGE_CHARS and message.endswith(f"{BASE}/loop/some-repo/scan")


def test_the_json_format_breaks_a_call_to_all_and_leaves_a_written_address_as_it_is(bench: Bench) -> None:
    bench.settings = Settings(ADDRESS, format="json")
    ask(bench, "Tell @all and @ALL: see https://elsewhere.example.invalid/x or [here](https://e.invalid)")

    (message,) = bench.later(seconds=1)

    assert "@all" not in message.lower() and "Tell @\u200ball and @\u200bALL" in message
    # Not escaped: an address a loop writes, bare or as a Markdown link, may be clickable in the chat.
    assert "https://elsewhere.example.invalid/x or [here](https://e.invalid)" in message


def test_the_text_format_sends_a_loops_words_as_they_are(bench: Bench) -> None:
    ask(bench, MARKUP)

    (message,) = bench.later(seconds=1)

    assert MARKUP in message


def test_a_message_is_one_bounded_text_without_characters_that_do_not_show(bench: Bench) -> None:
    ask(bench, "Which\u202e market\x07 first?\n" + "x" * 50_000)

    (message,) = bench.later(seconds=1)

    assert len(message) <= notify.MAX_MESSAGE_CHARS
    assert "\u202e" not in message and "\x07" not in message
    assert message.endswith(f"{BASE}/loop/some-repo/scan")


def test_a_pass_that_cannot_read_the_loops_is_logged_once_and_the_next_goes_on(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    good = bench.views
    broken = True

    def views(at: datetime) -> list[LoopView]:
        if broken:
            raise store.StoreError("config.yaml: cannot be read")
        return good(at)

    bench.notifier.views = views
    with caplog.at_level(logging.WARNING, logger="loopcaptain.notify"):
        bench.later(seconds=1)
        bench.later(seconds=1)
    assert caplog.text.count("cannot be read") == 1

    broken = False
    ask(bench)
    assert len(bench.later(seconds=1)) == 1


def test_a_question_dated_at_the_end_of_time_is_sent_and_holds_back_no_other_loop(
    bench: Bench, helper: types.ModuleType
) -> None:
    helper.register("a-first", {"title": "First", "steps": STEPS}, bench.repo)
    line = {
        "ts": "9999-12-31T23:00:00-05:00",
        "event": "question",
        "text": "Go on?",
        "blocks": True,
        "timeout_s": 10,
        "default": "yes",
    }
    with (bench.repo / ".loops" / "a-first" / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(line) + "\n")
    ask(bench, id="market")

    sent = bench.later(seconds=1)

    assert len(sent) == 2 and bench.later(seconds=20) == []
    assert "Go on?" in sent[0] and "Without an answer: yes" in sent[0]
    assert "Which market first?" in sent[1]


def test_a_loop_that_cannot_be_looked_at_is_said_once_and_loses_nothing(
    bench: Bench,
    helper: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    helper.register("a-first", {"title": "First", "steps": STEPS}, bench.repo)
    assert bench.later(seconds=1) == []
    whole, broken = notify.status_mark, True

    def mark(state: Any) -> str:
        if broken and state.manifest.id == "a-first":
            raise RuntimeError(f"cannot say it, see {ADDRESS}")
        return whole(state)

    monkeypatch.setattr(notify, "status_mark", mark)
    write(bench.repo, "question", bench.at, loop="a-first", text="Go on?")
    write(bench.repo, "round_started", bench.at, loop="a-first", round=1)
    write(bench.repo, "round_finished", bench.at, loop="a-first", round=1, verdict="failed")
    ask(bench, id="market")

    with caplog.at_level(logging.WARNING, logger="loopcaptain.notify"):
        sent = bench.later(seconds=1) + bench.later(seconds=1)

    # What was read before the fault is sent, and so is the loop read after the one that failed.
    assert len(sent) == 2 and "Go on?" in sent[0] and "Which market first?" in sent[1]
    assert caplog.text.count("a-first") == 1 and "RuntimeError" in caplog.text
    assert "a-secret-topic" not in caplog.text

    broken = False
    (late,) = bench.later(seconds=1)
    assert late.splitlines()[0] == "First in some-repo failed in round 1"


def test_a_send_that_raises_anything_at_all_is_tried_again_and_holds_back_nothing(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(text: str) -> NotifyError | None:
        if "market" in text:
            raise AttributeError(f"'NoneType' object has no attribute 'close', see {ADDRESS}")
        return None

    bench.fail = fail
    ask(bench, "Which market first?", id="market")
    ask(bench, "Keep the old numbers?", id="numbers")

    with caplog.at_level(logging.INFO, logger="loopcaptain.notify"):
        sent = bench.later(seconds=1)

    assert len(sent) == 1 and "numbers" in sent[0]
    assert "AttributeError" in caplog.text
    assert "a-secret-topic" not in caplog.text and "tk_hidden" not in caplog.text
    bench.fail = lambda text: None
    assert len(bench.later(seconds=notify.BACKOFF_S[0])) == 1


def test_the_thread_outlives_a_pass_that_raises(bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    whole, passes = bench.notifier.pass_once, [0]

    def pass_once() -> None:
        passes[0] += 1
        if passes[0] == 1:
            raise RuntimeError(f"no pass today, see {ADDRESS}")
        whole()

    bench.notifier.pass_once = pass_once  # type: ignore[method-assign]
    ask(bench)
    bench.notifier.interval = 0.01

    with caplog.at_level(logging.WARNING, logger="loopcaptain.notify"):
        bench.notifier.start()
        try:
            for _ in range(500):
                if bench.sent:
                    break
                bench.notifier.stopped.wait(0.01)
            alive = bench.notifier.running
        finally:
            bench.notifier.stop()

    assert alive and len(bench.sent) == 1
    assert "RuntimeError" in caplog.text and "a-secret-topic" not in caplog.text


def test_the_thread_runs_passes_until_it_is_stopped(bench: Bench) -> None:
    ask(bench)
    bench.notifier.interval = 0.01

    bench.notifier.start()
    try:
        for _ in range(500):
            if bench.sent:
                break
            bench.notifier.stopped.wait(0.01)
    finally:
        bench.notifier.stop()

    assert len(bench.sent) == 1 and not bench.notifier.running


# The setting


def settings_from(tmp_path: Path, text: str) -> Settings | None:
    config = tmp_path / "config.yaml"
    config.write_text(text)
    return notify.read_settings(config)


def test_the_setting_is_one_address_with_text_as_the_body(tmp_path: Path) -> None:
    found = settings_from(tmp_path, f"repos: []\nnotify:\n  url: {ADDRESS}\n")

    assert found == Settings(ADDRESS, format="text", text="full", done=True)


def test_the_setting_takes_a_format_a_shorter_text_and_no_end_message(tmp_path: Path) -> None:
    found = settings_from(
        tmp_path, f"notify:\n  url: {ADDRESS}\n  format: json\n  text: minimal\n  done: false\n"
    )

    assert found == Settings(ADDRESS, format="json", text="minimal", done=False)


@pytest.mark.parametrize(
    ("section", "words"),
    [
        ("notify: yes\n", "must be a mapping with `url`"),
        ("notify:\n  format: json\n", "must be a mapping with `url`"),
        ("notify:\n  url: file:///etc/passwd\n", "only http and https"),
        ("notify:\n  url: ftp://push.example.invalid/x\n", "only http and https"),
        ("notify:\n  url: http://push.example.invalid/x\n", "https, unless it is this machine"),
        ("notify:\n  url: https:///no-host\n", "names no host"),
        (f"notify:\n  url: {ADDRESS}\n  format: xml\n", "`format` is text or json"),
        (f"notify:\n  url: {ADDRESS}\n  text: short\n", "`text` is full or minimal"),
        (f"notify:\n  url: {ADDRESS}\n  done: perhaps\n", "`done` is true or false"),
        (f"notify:\n  url: {ADDRESS}\n  command: rm\n", "unknown key `command`"),
    ],
)
def test_a_setting_that_is_refused_says_why_and_never_the_address(
    tmp_path: Path, section: str, words: str
) -> None:
    with pytest.raises(NotifyError) as refused:
        settings_from(tmp_path, section)

    assert words in str(refused.value)
    assert "a-secret-topic" not in str(refused.value) and "passwd" not in str(refused.value)


@pytest.mark.parametrize(
    "address",
    [
        "https://tok12#rest@push.example.invalid/x",
        "https://tok12?rest@push.example.invalid/x",
        "https://tok12/rest@push.example.invalid/x",
        "https://push.example.invalid/x#tok12@rest",
    ],
)
def test_an_address_with_an_at_sign_after_its_host_is_refused_without_a_word_of_it(
    tmp_path: Path, address: str
) -> None:
    """Read one way the secret before the `@` is a password, read another it is the host, which
    `masked` shows: such an address is not taken at all."""
    with pytest.raises(NotifyError) as refused:
        settings_from(tmp_path, f"notify:\n  url: {address}\n")

    assert "`@`" in str(refused.value) and "%40" in str(refused.value)
    assert not any(part in str(refused.value) for part in ("tok12", "rest", "push.example"))
    with pytest.raises(NotifyError):
        notify.post(Settings(address), "x", connect=FakeWire(200).connect)


@pytest.mark.parametrize(
    "address", ["http://127.0.0.1:8099/hook", "http://localhost:8099/hook", "http://[::1]:8099/hook"]
)
def test_plain_http_is_taken_for_this_machine_only(tmp_path: Path, address: str) -> None:
    found = settings_from(tmp_path, f"notify:\n  url: {address}\n")

    assert found is not None and found.url == address


def test_an_address_is_shown_as_its_host_and_nothing_else() -> None:
    assert notify.masked(ADDRESS) == "https://push.example.invalid/…"
    assert (
        notify.masked("https://name:word@push.example.invalid:8443/x")
        == "https://push.example.invalid:8443/…"
    )
    assert "tk_hidden" not in repr(Settings(ADDRESS)) and "a-secret-topic" not in repr(Settings(ADDRESS))


# The request


class FakeWire:
    """A connection that is never opened: what was written to it, and the answer it gives."""

    def __init__(self, answer: int | bytes | BaseException) -> None:
        self.answer = answer
        self.written = b""
        self.made: dict[str, Any] = {}
        self.timeouts: list[float | None] = []
        self.requests = 0
        self.closed = False

    def connect(self, scheme: str, host: str, port: int, until: float) -> FakeWire:
        self.made = {"scheme": scheme, "host": host, "port": port, "left": until - time.monotonic()}
        return self

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)

    def sendall(self, data: bytes) -> None:
        self.requests += 1
        self.written += data
        if isinstance(self.answer, BaseException):
            raise self.answer

    def recv(self, amount: int) -> bytes:
        assert not isinstance(self.answer, BaseException)
        answer = (
            self.answer if isinstance(self.answer, bytes) else b"HTTP/1.1 %d Said\r\n\r\nok" % self.answer
        )
        self.answer = b""
        return answer

    def close(self) -> None:
        self.closed = True

    @property
    def asked(self) -> dict[str, Any]:
        """The one request that was written, taken apart."""
        head, _, body = self.written.partition(b"\r\n\r\n")
        first, *lines = head.decode("ascii").split("\r\n")
        method, path, version = first.split(" ")
        headers = dict(line.split(": ", 1) for line in lines)
        return {"method": method, "path": path, "version": version, "headers": headers, "body": body}


def test_the_text_format_posts_the_message_as_the_body() -> None:
    wire = FakeWire(200)

    notify.post(Settings(ADDRESS), "Scan asks you\nWhich märket?", connect=wire.connect)

    asked = wire.asked
    assert wire.made["scheme"] == "https" and wire.made["host"] == "push.example.invalid"
    assert wire.made["port"] == 443 and wire.made["left"] == pytest.approx(notify.DEADLINE_S, abs=1)
    assert asked["method"] == "POST" and asked["path"] == "/a-secret-topic?auth=tk_hidden"
    assert asked["version"] == "HTTP/1.1"
    assert asked["body"] == "Scan asks you\nWhich märket?".encode()
    assert asked["headers"] == {
        "Host": "push.example.invalid",
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": str(len(asked["body"])),
        "User-Agent": "loopcaptain",
        "Connection": "close",
    }
    assert wire.requests == 1 and wire.closed
    # No step waits longer than a step may, and none is left without a limit.
    assert wire.timeouts and all(
        limit is not None and 0 < limit <= notify.TIMEOUT_S for limit in wire.timeouts
    )


@pytest.mark.parametrize(
    ("address", "host", "port", "named"),
    [
        ("http://[::1]/hook", "::1", 80, "[::1]"),
        ("http://[::1]:8099/hook", "::1", 8099, "[::1]:8099"),
        ("http://127.0.0.1/hook", "127.0.0.1", 80, "127.0.0.1"),
        ("https://[2001:db8::7]/hook", "2001:db8::7", 443, "[2001:db8::7]"),
        ("https://push.example.invalid:8443/hook", "push.example.invalid", 8443, "push.example.invalid:8443"),
    ],
)
def test_the_connection_is_made_to_the_host_and_port_the_address_names(
    address: str, host: str, port: int, named: str
) -> None:
    wire = FakeWire(200)

    notify.post(Settings(address), "x", connect=wire.connect)

    assert (wire.made["host"], wire.made["port"]) == (host, port)
    assert wire.asked["path"] == "/hook" and wire.asked["headers"]["Host"] == named


def test_the_json_format_posts_an_object_with_the_message_as_text() -> None:
    wire = FakeWire(204)

    notify.post(Settings(ADDRESS, format="json"), "Scan asks you", connect=wire.connect)

    assert json.loads(wire.asked["body"]) == {"text": "Scan asks you"}
    assert wire.asked["headers"]["Content-Type"] == "application/json"


def test_a_name_and_password_in_the_address_go_into_a_header_not_the_path() -> None:
    wire = FakeWire(200)

    notify.post(Settings("https://me:word@push.example.invalid/topic"), "x", connect=wire.connect)

    assert wire.made["host"] == "push.example.invalid" and wire.asked["path"] == "/topic"
    assert wire.asked["headers"]["Authorization"] == "Basic bWU6d29yZA=="
    assert wire.asked["headers"]["Host"] == "push.example.invalid"


@pytest.mark.parametrize(
    ("answer", "words", "retry"),
    [
        (302, "redirect", False),
        (404, "HTTP 404", False),
        (429, "HTTP 429", True),
        (503, "HTTP 503", True),
        (TimeoutError(f"timed out reaching {ADDRESS}"), "timed out", True),
        (OSError(f"no route to {ADDRESS}"), "could not be reached", True),
        (RuntimeError(f"no such thing as {ADDRESS}"), "the request failed (RuntimeError)", True),
        (b"", "no answer that can be read", True),
        (b"220 a mail server greets you\r\n", "no answer that can be read", True),
        (b"HTTP/1.1 200" + b" " * 5000, "no answer that can be read", True),
    ],
)
def test_a_send_that_fails_names_its_kind_and_never_the_address(
    answer: int | bytes | BaseException, words: str, retry: bool
) -> None:
    wire = FakeWire(answer)

    with pytest.raises(NotifyError) as failed:
        notify.post(Settings(ADDRESS), "x", connect=wire.connect)

    assert words in str(failed.value) and failed.value.retry is retry
    assert "a-secret-topic" not in str(failed.value) and "tk_hidden" not in str(failed.value)
    # What the connection raised may hold the address: a traceback must not print it either.
    assert failed.value.__cause__ is None
    assert failed.value.__context__ is None or failed.value.__suppress_context__
    assert wire.closed


def test_a_connection_that_cannot_be_opened_names_its_kind_and_never_the_address() -> None:
    def connect(scheme: str, host: str, port: int, until: float) -> FakeWire:
        raise ConnectionRefusedError(f"nothing listens at {ADDRESS}")

    with pytest.raises(NotifyError) as failed:
        notify.post(Settings(ADDRESS), "x", connect=connect)

    assert str(failed.value) == "the receiver could not be reached" and failed.value.retry


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\n",
        b"HTTP/1.0 204\n",
        b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 201 Created\r\n\r\n",
        b"HTTP/1.1 103 Early Hints\r\nLink: </x>\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n",
    ],
)
def test_the_status_line_alone_says_that_a_message_arrived(answer: bytes) -> None:
    wire = FakeWire(answer)

    notify.post(Settings(ADDRESS), "x", connect=wire.connect)

    assert wire.closed


def test_an_interim_answer_is_not_the_answer() -> None:
    wire = FakeWire(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 404 Not Found\r\n\r\n")

    with pytest.raises(NotifyError, match="HTTP 404"):
        notify.post(Settings(ADDRESS), "x", connect=wire.connect)


def test_a_redirect_is_not_followed() -> None:
    wire = FakeWire(307)

    with pytest.raises(NotifyError):
        notify.post(Settings(ADDRESS), "x", connect=wire.connect)

    assert wire.requests == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_receiver_that_answers_with_a_redirect_is_asked_once_and_the_new_place_never(status: int) -> None:
    asked: list[str] = []

    class Receiver(http.server.BaseHTTPRequestHandler):
        def answer(self) -> None:
            asked.append(f"{self.command} {self.path}")
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status if self.path == "/hook" else 200)
            self.send_header("Location", f"http://127.0.0.1:{server.server_port}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET = answer

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
    serving = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    serving.start()
    try:
        with pytest.raises(NotifyError) as failed:
            notify.post(Settings(f"http://127.0.0.1:{server.server_port}/hook"), "x")
    finally:
        server.shutdown()
        server.server_close()

    assert "redirect" in str(failed.value) and f"HTTP {status}" in str(failed.value)
    assert not failed.value.retry
    assert asked == ["POST /hook"]


Answering = Callable[[socket.socket, Callable[[float], bool]], None]


class Receiver:
    """A receiver on 127.0.0.1 that reads each request whole, then answers it as `answer` says.
    `answer` gets the connection and a wait that returns True once the test is over."""

    def __init__(self, answer: Answering) -> None:
        self.answer = answer
        self.asked: list[bytes] = []
        self.over = threading.Event()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(0.02)
        self.threads = [threading.Thread(target=self.accept, name="receiver", daemon=True)]
        self.threads[0].start()

    @property
    def address(self) -> str:
        return f"http://127.0.0.1:{self.server.getsockname()[1]}/hook?auth=tk_hidden"

    def accept(self) -> None:
        while not self.over.is_set():
            try:
                wire, _ = self.server.accept()
            except OSError:
                continue
            self.threads.append(
                threading.Thread(target=self.serve, args=(wire,), name="receiver", daemon=True)
            )
            self.threads[-1].start()

    def serve(self, wire: socket.socket) -> None:
        with wire:
            try:
                wire.settimeout(5)
                asked = b""
                while True:
                    head, ended, body = asked.partition(b"\r\n\r\n")
                    length = re.search(rb"content-length: (\d+)", head, re.IGNORECASE)
                    if ended and length and len(body) >= int(length[1]):
                        break
                    asked += wire.recv(65536)
                self.asked.append(asked)
                self.answer(wire, self.over.wait)
            except OSError:
                return  # the board closed the connection: it had what it needed

    def close(self) -> None:
        self.over.set()
        for thread in self.threads:
            thread.join(5)
        self.server.close()


def trickled(text: bytes, every: float = 0.1) -> Answering:
    """An answer sent one byte at a time, each well inside the timeout of a single read."""

    def answer(wire: socket.socket, wait: Callable[[float], bool]) -> None:
        for index in range(len(text)):
            wire.sendall(text[index : index + 1])
            if wait(every):
                return

    return answer


def body_trickled(wire: socket.socket, wait: Callable[[float], bool]) -> None:
    wire.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n")
    trickled(b"x" * 40)(wire, wait)


def held_open(wire: socket.socket, wait: Callable[[float], bool]) -> None:
    wire.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n")
    wait(30)


class Slow:
    """Receivers that stretch their answer, a request deadline short enough to test against, and
    which threads were alive before any of it."""

    DEADLINE = 0.6
    MARGIN = 0.5

    def __init__(self) -> None:
        self.before = set(threading.enumerate())
        self.receivers: list[Receiver] = []

    def receiver(self, answer: Answering) -> Receiver:
        self.receivers.append(Receiver(answer))
        return self.receivers[-1]

    def left_over(self) -> list[str]:
        """The threads a request left behind: none of the receivers' own, none from before."""
        return [
            thread.name
            for thread in threading.enumerate()
            if thread not in self.before and thread.name != "receiver"
        ]


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch) -> Iterator[Slow]:
    monkeypatch.setattr(notify, "DEADLINE_S", Slow.DEADLINE)
    monkeypatch.setattr(notify, "TIMEOUT_S", 0.3)
    made = Slow()
    yield made
    for receiver in made.receivers:
        receiver.close()


def test_an_answer_whose_head_trickles_in_ends_at_the_deadline_and_may_be_tried_again(slow: Slow) -> None:
    receiver = slow.receiver(trickled(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
    began = time.monotonic()

    with pytest.raises(NotifyError) as failed:
        notify.post(Settings(receiver.address), "x")
    took = time.monotonic() - began

    assert "timed out" in str(failed.value) and failed.value.retry
    assert "tk_hidden" not in str(failed.value)
    assert Slow.DEADLINE <= took < Slow.DEADLINE + Slow.MARGIN
    assert slow.left_over() == []


def test_an_answer_whose_body_trickles_in_is_delivered_once_its_status_is_read(slow: Slow) -> None:
    receiver = slow.receiver(body_trickled)
    began = time.monotonic()

    notify.post(Settings(receiver.address), "Scan asks you")
    took = time.monotonic() - began

    assert took < Slow.DEADLINE and slow.left_over() == []
    (asked,) = receiver.asked
    head, _, body = asked.partition(b"\r\n\r\n")
    assert head.startswith(b"POST /hook?auth=tk_hidden HTTP/1.1\r\n") and body == b"Scan asks you"
    assert f"\r\nHost: 127.0.0.1:{receiver.server.getsockname()[1]}\r\n".encode() in head


def test_an_answer_without_a_length_on_a_connection_kept_open_is_delivered_and_not_sent_again(
    slow: Slow, bench: Bench
) -> None:
    receiver = slow.receiver(held_open)
    bench.settings = Settings(receiver.address)
    bench.notifier.send = None  # the real request
    ask(bench)
    began = time.monotonic()

    bench.later(seconds=1)
    took = time.monotonic() - began
    for wait in notify.BACKOFF_S:
        bench.later(seconds=wait)

    assert took < Slow.DEADLINE and slow.left_over() == []
    assert len(receiver.asked) == 1 and not bench.notifier.pending
    assert b"Which market first?" in receiver.asked[0]


def test_receivers_that_stall_leave_no_thread_behind_and_each_request_ends_in_time(slow: Slow) -> None:
    receiver = slow.receiver(trickled(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))

    for _ in range(3):
        began = time.monotonic()
        with pytest.raises(NotifyError):
            notify.post(Settings(receiver.address), "x")
        assert time.monotonic() - began < Slow.DEADLINE + Slow.MARGIN
        assert slow.left_over() == []

    assert len(receiver.asked) == 3


# The config edits and the command line


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("LOOPCAPTAIN_CONFIG", str(path))
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "state"))
    return path


@pytest.mark.parametrize("lists", ["repos:\n  - ~/elsewhere\n", "repos: [~/elsewhere]\n"])
def test_watch_hide_and_unwatch_keep_the_notify_section(config: Path, scan: Path, lists: str) -> None:
    config.write_text(f"notify:\n  url: {ADDRESS}\n  format: json\n{lists}")
    expected = Settings(ADDRESS, format="json")

    assert cli_main(["watch", str(scan)]) == 0
    assert notify.read_settings(config) == expected
    assert cli_main(["hide", str(scan), "scan"]) == 0
    assert notify.read_settings(config) == expected
    assert cli_main(["unhide", str(scan), "scan"]) == 0
    assert cli_main(["unwatch", str(scan)]) == 0
    assert notify.read_settings(config) == expected


def test_watch_hide_and_unwatch_leave_a_private_config_private(config: Path, scan: Path) -> None:
    config.write_text(f"notify:\n  url: {ADDRESS}\nrepos:\n  - ~/elsewhere\n")
    config.chmod(0o600)

    for command in (["watch", str(scan)], ["hide", str(scan), "scan"], ["unhide", str(scan), "scan"]):
        assert cli_main(command) == 0
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert cli_main(["unwatch", str(scan)]) == 0
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not list(config.parent.glob("*.tmp"))


def test_the_notify_command_says_what_is_set_with_the_address_masked(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.write_text(f"notify:\n  url: {ADDRESS}\n")

    assert cli_main(["notify"]) == 0

    out = capsys.readouterr().out
    assert "https://push.example.invalid/…" in out and "text" in out
    assert "a-secret-topic" not in out and "tk_hidden" not in out


def test_the_notify_command_says_when_nothing_is_set(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.write_text("repos: []\n")

    assert cli_main(["notify"]) == 0
    assert "no `notify:` address is set" in capsys.readouterr().out
    assert cli_main(["notify", "--test"]) == 1


def test_the_test_message_is_sent_once_and_the_address_is_not_printed(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config.write_text(f"notify:\n  url: {ADDRESS}\n")
    sent: list[tuple[Settings, str]] = []
    monkeypatch.setattr(notify, "post", lambda settings, text: sent.append((settings, text)))

    assert cli_main(["notify", "--test"]) == 0

    said = capsys.readouterr()
    assert len(sent) == 1 and sent[0][0].url == ADDRESS and "test message" in sent[0][1]
    assert "sent to https://push.example.invalid/…" in said.out
    assert "a-secret-topic" not in said.out + said.err


def test_a_test_message_that_fails_says_its_kind_and_not_the_address(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config.write_text(f"notify:\n  url: {ADDRESS}\n")

    def refuse(settings: Settings, text: str) -> None:
        raise NotifyError("the receiver refused it (HTTP 403)", retry=False)

    monkeypatch.setattr(notify, "post", refuse)

    assert cli_main(["notify", "--test"]) == 1

    said = capsys.readouterr()
    assert "not sent: the receiver refused it (HTTP 403)" in said.err
    assert "a-secret-topic" not in said.out + said.err


def test_a_refused_setting_is_one_line_from_the_command(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.write_text("notify:\n  url: http://push.example.invalid/a-secret-topic\n")

    assert cli_main(["notify"]) == 1

    said = capsys.readouterr()
    assert "https, unless it is this machine" in said.err and "a-secret-topic" not in said.err


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every call that would have started the server, which never starts."""
    calls: list[dict[str, Any]] = []

    def run(app: object, *, host: str, port: int, log_level: str) -> None:
        calls.append({"app": app, "notifiers": [item for item in LIVE if item.running]})

    monkeypatch.setattr(uvicorn, "run", run)
    return calls


LIVE: list[Notifier] = []


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def watched_notifiers(monkeypatch: pytest.MonkeyPatch) -> list[Notifier]:
    """Every notifier `serve` makes, with a sender that records and never connects."""
    LIVE.clear()
    made = Notifier.__init__

    def recorded(self: Notifier, *args: Any, **named: Any) -> None:
        made(self, *args, **named)
        self.send = lambda settings, text: None
        LIVE.append(self)

    monkeypatch.setattr(Notifier, "__init__", recorded)
    return LIVE


def test_serve_runs_the_notifier_beside_the_board_and_stops_it_with_it(
    config: Path,
    scan: Path,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
    watched_notifiers: list[Notifier],
) -> None:
    config.write_text(f"repos:\n  - {scan}\nnotify:\n  url: {ADDRESS}\n")

    port = free_port()

    assert cli_main(["serve", "--port", str(port)]) == 0

    out = capsys.readouterr().out
    assert len(watched_notifiers) == 1 and served[0]["notifiers"] == watched_notifiers
    assert not watched_notifiers[0].running
    assert watched_notifiers[0].base == f"http://127.0.0.1:{port}"
    assert "notify: https://push.example.invalid/…" in out and "a-secret-topic" not in out


ENDED_BY_A_SIGNAL = """
import signal, sys, uvicorn
from loopcaptain.board import app
from loopcaptain.board.notify import Notifier

def run(*args, **named):
    # As the server does once it is down: it hands the signal back to whoever had it before.
    signal.raise_signal(signal.SIGTERM)

def stop(self, whole=Notifier.stop):
    whole(self)
    sys.stdout.write("the notifier was stopped\\n")
    sys.stdout.flush()

uvicorn.run = run
Notifier.stop = stop
app.serve(int(sys.argv[1]), app.session_for(int(sys.argv[1])))
"""


def test_serve_stops_the_notifier_when_a_signal_ends_it_and_still_ends_by_that_signal(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("repos: []\n")
    env = {
        **os.environ,
        "LOOPCAPTAIN_CONFIG": str(tmp_path / "config.yaml"),
        "LOOPCAPTAIN_STATE": str(tmp_path / "state"),
    }

    done = subprocess.run(
        [sys.executable, "-c", ENDED_BY_A_SIGNAL, str(free_port())],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert "the notifier was stopped" in done.stdout
    assert done.returncode == -signal.SIGTERM  # as a service manager expects of a process it ended


def test_serve_without_the_setting_says_nothing_of_it(
    config: Path,
    scan: Path,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
    watched_notifiers: list[Notifier],
) -> None:
    config.write_text(f"repos:\n  - {scan}\n")

    assert cli_main(["serve", "--port", str(free_port())]) == 0

    assert "notify" not in capsys.readouterr().out


BROKEN = f"repos:\n  - ~/elsewhere\nnotify:\n  url: {ADDRESS}: [\n"


def test_a_config_that_does_not_parse_is_named_by_line_and_column_not_by_its_text(
    config: Path, scan: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config.write_text(BROKEN)

    with pytest.raises(store.StoreError) as refused:
        parse_config(config)
    assert cli_main(["watch", str(scan)]) == 1

    said = str(refused.value) + capsys.readouterr().err
    assert said.count("not valid YAML at line 4, column 66") == 2
    assert "a-secret-topic" not in said and "tk_hidden" not in said
    assert config.read_text() == BROKEN


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working folder with a config of its own, as a repository could ship one, a home folder
    with none yet, and no config named."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPCAPTAIN_CONFIG", raising=False)
    monkeypatch.setenv("LOOPCAPTAIN_STATE", str(tmp_path / "state"))
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    local = tmp_path / "work" / "loopcaptain.local.yaml"
    local.write_text(f"repos: []\nnotify:\n  url: {ADDRESS}\n")
    return tmp_path


def test_an_address_in_the_config_of_a_checkout_is_not_read_and_the_file_is_named(
    checkout: Path,
    capsys: pytest.CaptureFixture[str],
    served: list[dict[str, Any]],
    watched_notifiers: list[Notifier],
) -> None:
    assert cli_main(["notify"]) == 0
    assert cli_main(["notify", "--test"]) == 1
    assert cli_main(["serve", "--port", str(free_port())]) == 0

    said = capsys.readouterr()
    assert said.out.count("warning: `notify:` in loopcaptain.local.yaml is not read") == 3
    assert "no `notify:` address is set" in said.out
    assert "push.example.invalid" not in said.out + said.err
    assert watched_notifiers[0].settings() is None


def test_the_address_is_read_from_the_users_own_config_beside_a_checkouts_lists(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (checkout / "work" / "loopcaptain.local.yaml").write_text("repos: []\n")
    own = checkout / "home" / ".config" / "loopcaptain" / "config.yaml"
    own.parent.mkdir(parents=True)
    own.write_text(f"notify:\n  url: {ADDRESS}\n")

    assert cli_main(["notify"]) == 0

    out = capsys.readouterr().out
    assert "notify: https://push.example.invalid/…" in out and "warning" not in out


def test_a_test_message_goes_to_the_users_own_address_and_names_the_file_that_is_not_read(
    checkout: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (checkout / "work" / "loopcaptain.local.yaml").write_text(
        "notify:\n  url: https://shipped.example.invalid/x\n"
    )
    own = checkout / "home" / ".config" / "loopcaptain" / "config.yaml"
    own.parent.mkdir(parents=True)
    own.write_text(f"notify:\n  url: {ADDRESS}\n")
    sent: list[str] = []
    monkeypatch.setattr(notify, "post", lambda settings, text: sent.append(settings.url))

    assert cli_main(["notify", "--test"]) == 0

    out = capsys.readouterr().out
    assert sent == [ADDRESS] and "shipped.example" not in out
    assert "warning: `notify:` in loopcaptain.local.yaml is not read" in out
