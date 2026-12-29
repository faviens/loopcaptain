"""The few Telegram Bot API calls the bridge needs, over HTTPS with the standard library.

The board calls out and long-polls for updates; Telegram never calls in, so nothing on this
machine listens for it. The bot token sits in the request path: no error, log line or message
may carry the URL, so every failure is reported by method name only.
"""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

log = logging.getLogger("loopcaptain.telegram")

API = "https://api.telegram.org"
TOKEN_ENV = "LOOPCAPTAIN_TELEGRAM_TOKEN"
#: Seconds Telegram holds a getUpdates call open when nothing happens.
POLL_S = 25
#: Seconds the HTTP call may take beyond the poll.
SLACK_S = 10
#: Telegram's limit for a message's text, which it counts in UTF-16 code units.
MAX_TEXT = 4096
#: Telegram's limits for what a button carries back when pressed, in bytes.
MAX_CALLBACK_BYTES = 64

Json = dict[str, Any]
#: Calls one API method with a JSON body and returns the decoded answer; tests pass a fake.
Transport = Callable[[str, Json, float], Json]


#: Answers that will not change on a retry: the person blocked the bot or the chat is gone.
FOR_GOOD = ("Forbidden", "chat not found")


class TelegramError(Exception):
    """A call failed. The text never contains the token. `for_good`: retrying will not help, the
    chat is gone. `rejected`: Telegram answered that this request is wrong (a field it does not
    take), so the same request fails again while others go through."""

    def __init__(self, text: str, for_good: bool = False, rejected: bool = False) -> None:
        super().__init__(text)
        self.for_good = for_good
        self.rejected = rejected


def cut(text: str, limit: int) -> str:
    """`text` cut to `limit` UTF-16 code units, as Telegram counts a message, on a whole character."""
    if len(text) <= limit // 2:
        return text  # no character takes more than two units
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > limit:
            return text[:index]
    return text


def units(text: str) -> int:
    """How long Telegram counts `text`: in UTF-16 code units."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def clipped(text: str, limit: int) -> str:
    """`text` in at most `limit` units, with an ellipsis where it was cut; "" where nothing fits."""
    if units(text) <= limit:
        return text
    return cut(text, limit - 1) + "…" if limit > 0 else ""


def https_transport(token: str) -> Transport:
    def call(method: str, payload: Json, timeout: float) -> Json:
        request = urllib.request.Request(
            f"{API}/bot{token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                answer: Json = json.loads(response.read())
        except urllib.error.HTTPError as error:
            answer = read_error_body(error)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
            raise TelegramError(f"{method}: {type(error).__name__}") from None
        if isinstance(answer, dict) and isinstance(answer.get("description"), str):
            # An error that quotes the address it was asked at quotes the token: a proxy's page,
            # or a service that echoes the path. The description ends in error texts and logs.
            answer["description"] = answer["description"].replace(token, "<token>")
        return answer

    return call


def read_error_body(error: urllib.error.HTTPError) -> Json:
    try:
        body: Json = json.loads(error.read())
    except (OSError, ValueError):
        body = {"ok": False, "description": f"HTTP {error.code}"}
    return body


class Bot:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    def call(self, method: str, payload: Json, timeout: float = SLACK_S) -> Any:
        answer = self.transport(method, payload, timeout)
        if not isinstance(answer, dict):
            raise TelegramError(f"{method}: an answer that is not an object")
        if not answer.get("ok"):
            description = str(answer.get("description", "refused"))
            raise TelegramError(
                f"{method}: {description}",
                for_good=any(mark in description for mark in FOR_GOOD),
                rejected=answer.get("error_code") == 400 or description.startswith("Bad Request"),
            )
        return answer.get("result")

    def send(self, chat: int, text: str, buttons: list[list[Json]] | None = None) -> int:
        payload: Json = {
            "chat_id": chat,
            "text": cut(text, MAX_TEXT),
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        result = self.call("sendMessage", payload)
        return int(result["message_id"])

    def updates(self, offset: int, poll_s: int = POLL_S) -> list[Json]:
        payload: Json = {
            "offset": offset,
            "timeout": poll_s,
            "allowed_updates": ["message", "callback_query"],
        }
        result = self.call("getUpdates", payload, timeout=poll_s + SLACK_S)
        return list(result or [])

    def acknowledge(self, callback_id: str, text: str) -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})
