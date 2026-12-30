<!-- Written by scripts/docs_pages.py from the code: `make docs-pages`. Do not edit. -->

# The command line

`loopcaptain <command>`; from a checkout, `uv run loopcaptain <command>`.

## `serve`

The board on 127.0.0.1.

```text
loopcaptain serve [-h] [--port PORT] [--host-name NAME]
```

| Argument | Meaning |
|---|---|
| `--port` | the port on 127.0.0.1, default 8484 |
| `--host-name` | also answer to this host name, as a proxy such as `tailscale serve` forwards it; repeatable |

## `validate`

Check a repository's .loops folders.

```text
loopcaptain validate [-h] [--strict] repo
```

| Argument | Meaning |
|---|---|
| `repo` | the repository whose .loops folders are checked |
| `--strict` | count warnings as problems |

## `emit`

Append one event to a loop's log, its fields as key=value pairs, for a loop in shell.

```text
loopcaptain emit [-h] [--repo REPO] loop event [fields ...]
```

| Argument | Meaning |
|---|---|
| `loop` | the loop's id, the name of its folder in .loops/ |
| `event` | the event to append, one of: round_started, step_started, step_finished, finding_closed, round_finished, question, question_closed, check, inbox_read, loop_started, loop_stopped, heartbeat |
| `fields` | key=value; a value is read as JSON where it parses (round=2, blocks=true, ids='["a"]'), and as text where the field is text (commit=1234567) |
| `--repo` | the repository the loop lives in, default: this folder |

## `schema`

Write the protocol as JSON Schema.

```text
loopcaptain schema [-h] target
```

| Argument | Meaning |
|---|---|
| `target` | the folder the schema files are written into |

## `doctor`

Send a loop a stop and check that it takes it and ends.

```text
loopcaptain doctor [-h] [--timeout TIMEOUT] repo loop
```

| Argument | Meaning |
|---|---|
| `repo` | the repository the loop lives in |
| `loop` | the loop's id, the name of its folder in .loops/ |
| `--timeout` | seconds to wait, default 600 |

## `watch`

Add a repository, or with --root a folder of them, to the board.

```text
loopcaptain watch [-h] [--root] path
```

| Argument | Meaning |
|---|---|
| `path` | a repository, or with --root a folder of repositories |
| `--root` | every sub-folder with .loops/ is a repository |

## `unwatch`

Take a folder off the board.

```text
loopcaptain unwatch [-h] path
```

| Argument | Meaning |
|---|---|
| `path` | the folder to take off, however the config spells it |

## `status`

Where every watched loop stands, in a terminal.

```text
loopcaptain status [-h] [--all] [--json] [--watch [SECONDS]]
```

| Argument | Meaning |
|---|---|
| `--all` | hidden and finished loops too |
| `--json` | every loop as a JSON line, for a script or a status bar; hidden and finished loops are left out unless --all is given |
| `--watch` | print again every SECONDS (4 where none is given, a day at most) until Ctrl-C |

## `inbox`

What the person sent a loop since the last call, one line each, for a loop in shell.

```text
loopcaptain inbox [-h] [--repo REPO] [--json] loop
```

| Argument | Meaning |
|---|---|
| `loop` | the loop's id, the name of its folder in .loops/ |
| `--repo` | the repository the loop lives in, default: this folder |
| `--json` | every entry as a JSON line, with signed and stale |

## `hide`

Take one loop off the board's first page and out of its figures.

```text
loopcaptain hide [-h] repo loop
```

| Argument | Meaning |
|---|---|
| `repo` | the repository the loop lives in |
| `loop` | the loop's id, the name of its folder in .loops/ |

## `unhide`

Show a hidden loop on the first page again.

```text
loopcaptain unhide [-h] repo loop
```

| Argument | Meaning |
|---|---|
| `repo` | the repository the loop lives in |
| `loop` | the loop's id, the name of its folder in .loops/ |

## `helper`

Print the helper a Python loop pastes, loops.py.

```text
loopcaptain helper [-h] [--write PATH]
```

| Argument | Meaning |
|---|---|
| `--write` | write it to this file, or as loops.py into this folder, replacing an earlier copy |

## `demo`

Write the example loop into a folder and watch it; costs nothing.

```text
loopcaptain demo [-h] [--target TARGET] [--no-watch]
```

| Argument | Meaning |
|---|---|
| `--target` | the folder the example loop is written into, default ~/.local/share/loopcaptain/demo |
| `--no-watch` | write it, but leave the config alone |

## `mcp-config`

How one coding agent adds the MCP server.

```text
loopcaptain mcp-config [-h] [--checkout CHECKOUT] [--markdown] [agent]
```

| Argument | Meaning |
|---|---|
| `agent` | claude-code, codex, gemini, cursor, ... |
| `--checkout` | the folder of this repository, if run from one |
| `--markdown` | print the page for every agent |

## `hook`

Report a turn of an agent session as a round and hand it what you sent; an agent runs this as its Stop hook, with the hook's JSON on standard input.

```text
loopcaptain hook [-h] [--loop LOOP] [--title TITLE] [--goal GOAL]
                        {stop}
```

| Argument | Meaning |
|---|---|
| `event` | the hook event it is run for: stop |
| `--loop` | the loop's id; default: one made from the session id |
| `--title` | the loop's title, set when the loop is first written |
| `--goal` | the loop's goal, set when the loop is first written |

## `hook-config`

The settings that make one coding agent run the hook.

```text
loopcaptain hook-config [-h] [--checkout CHECKOUT] [agent]
```

| Argument | Meaning |
|---|---|
| `agent` | claude-code, codex |
| `--checkout` | the folder of this repository, if run from one |

## `notify`

Say where the board sends its messages, the address shown as its host alone.

```text
loopcaptain notify [-h] [--test]
```

| Argument | Meaning |
|---|---|
| `--test` | send one test message to that address |

## `spec`

Print LOOPS.md, the protocol to paste into a loop.

```text
loopcaptain spec [-h]
```

## `mcp`

Run the MCP server on stdio.

```text
loopcaptain mcp [-h]
```

## `machines`

The other machines whose loops this board shows; without a word more, the list of them.

```text
loopcaptain machines [-h] {add,remove,sync} ...
```

| Argument | Meaning |
|---|---|
| `action` |  |

## `far-end`

Answer one request of another machine's `machines sync`: JSON on standard input, JSON out.

```text
loopcaptain far-end [-h]
```

## `telegram`

Message a Telegram chat when a loop needs you, and take answers back.

```text
loopcaptain telegram [-h] [--pair]
```

| Argument | Meaning |
|---|---|
| `--pair` | allow the private chat that sends the code this prints |
