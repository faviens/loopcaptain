"""The `telegram:` part of the person's own config file, and the one edit pairing makes to it.

```yaml
telegram:
  chats: [123456789]          # who may read and steer; pairing adds to it
  text: minimal               # minimal: loop name and status only; full: the question and its choices
  board_url: https://box.example.ts.net   # optional: each message links to the loop's page
```

The bot token is not in the file: it comes from `LOOPCAPTAIN_TELEGRAM_TOKEN`. Pairing adds one
chat id and keeps every other line, comment and the file's mode, where `chats` is a list on one
line or not there yet (`with_chat`). A list written one chat a line is written anew by the YAML
writer, without the file's comments. The editing code `loopcaptain watch` uses (`edit_config` in
`board/discover.py`) knows top-level lists of folders only, so the edit of this section lives here.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from loopcaptain.board.discover import unparsed
from loopcaptain.protocol.store import StoreError

TextMode = Literal["minimal", "full"]
SECTION = "telegram"


@dataclass(frozen=True)
class TelegramSettings:
    chats: frozenset[int] = frozenset()
    text: TextMode = "minimal"
    board_url: str = ""


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        # The parser's own words quote the line it stopped at, which may be the `notify` address.
        raise StoreError(f"{path.name}: {unparsed(error)}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise StoreError(f"{path.name}: expected a mapping")
    return data


def parse_settings(data: dict[str, Any], name: str = "config") -> TelegramSettings:
    section = data.get(SECTION) or {}
    if not isinstance(section, dict):
        raise StoreError(f"{name}: `{SECTION}` must be a mapping")
    chats = section.get("chats") or []
    if not isinstance(chats, list) or not all(
        isinstance(chat, int) and not isinstance(chat, bool) for chat in chats
    ):
        raise StoreError(f"{name}: `{SECTION}.chats` must be a list of chat ids")
    if any(chat <= 0 for chat in chats):
        # Telegram numbers a private chat above 0; a group or channel, below. In a group every
        # member could steer, so one is refused here and not only ignored when it writes.
        raise StoreError(f"{name}: `{SECTION}.chats` takes private chats only, ids above 0")
    text = section.get("text", "minimal")
    if text not in ("minimal", "full"):
        raise StoreError(f"{name}: `{SECTION}.text` is `minimal` or `full`")
    board_url = section.get("board_url", "") or ""
    if not isinstance(board_url, str) or (board_url and not board_url.startswith("https://")):
        raise StoreError(f"{name}: `{SECTION}.board_url` must start with https://")
    return TelegramSettings(frozenset(chats), text, board_url.rstrip("/"))


def load_settings(path: Path | None) -> TelegramSettings:
    return parse_settings(read_yaml(path), path.name) if path else TelegramSettings()


def with_chat(text: str, chat: int) -> str | None:
    """The config's text with one chat added to `telegram.chats`, every other line and comment as
    it was; None where the section is written in a way this does not edit."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    heads = [n for n, line in enumerate(lines) if re.fullmatch(rf"{SECTION}:\s*(#.*)?\n", line)]
    if not heads:
        if re.search(rf"^{SECTION}\s*:", text, re.MULTILINE):
            return None
        return "".join([*lines, f"{SECTION}:\n", f"  chats: [{chat}]\n"])
    if len(heads) > 1:
        return None
    inside = []
    for number in range(heads[0] + 1, len(lines)):
        if lines[number].strip() and not lines[number][0].isspace():
            break
        inside.append(number)
    for number in inside:
        listed = re.fullmatch(r"(\s+chats:\s*)\[([^\[\]#]*)\](\s*(#.*)?)\n", lines[number])
        if listed:
            before = listed.group(2).strip()
            lines[number] = f"{listed.group(1)}[{before + ', ' if before else ''}{chat}]{listed.group(3)}\n"
            return "".join(lines)
    if any(re.match(r"\s+chats\s*:", lines[number]) for number in inside):
        return None
    keys = [lines[number] for number in inside if re.match(r"\s+[^\s#]", lines[number])]
    indent = keys[0][: len(keys[0]) - len(keys[0].lstrip())] if keys else "  "
    lines.insert(heads[0] + 1, f"{indent}chats: [{chat}]\n")
    return "".join(lines)


def reads_as(text: str, expected: dict[str, Any]) -> bool:
    try:
        return bool(yaml.safe_load(text) == expected)
    except yaml.YAMLError:
        return False


def add_chat(path: Path, chat: int) -> None:
    """Allow one more chat, keeping the rest of the file and its mode. The edited text is taken
    only if it reads back as exactly the config with that chat added; otherwise the file is
    written anew from its data, without its comments."""
    data = read_yaml(path)
    section = data.get(SECTION) or {}
    if not isinstance(section, dict):
        raise StoreError(f"{path.name}: `{SECTION}` must be a mapping")
    chats = list(section.get("chats") or [])
    if chat in chats:
        return
    updated = {**data, SECTION: {**section, "chats": [*chats, chat]}}
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        mode = stat.S_IMODE(path.stat().st_mode) if path.is_file() else None
        edited = with_chat(text, chat)
        if edited is None or not reads_as(edited, updated):
            edited = yaml.safe_dump(updated, sort_keys=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        aside = path.with_name(path.name + ".tmp")
        aside.write_text(edited, encoding="utf-8")
        if mode is not None:
            os.chmod(aside, mode)  # the list of who may steer stays as private as the person made it
        os.replace(aside, path)
    except OSError as error:
        raise StoreError(f"{path.name}: cannot be written ({type(error).__name__})") from error
