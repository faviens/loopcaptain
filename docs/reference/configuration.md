# Configuration

## Which repositories the board watches

A YAML file with two lists. The first found wins: the file
`LOOPCAPTAIN_CONFIG` names, `loopcaptain.local.yaml` in the folder the board
starts in, `~/.config/loopcaptain/config.yaml`. `loopcaptain watch` and
`unwatch` edit it. A `LOOPCAPTAIN_CONFIG` that names no file is an error,
not a fall-back to the next place.

```yaml
roots:       # every direct sub-folder that has a .loops/ folder is a repository
  - ~/projects
repos:       # single repositories
  - ~/work/research-loop
hidden:      # loops left off the first page; `loopcaptain hide` and `unhide` edit this list
  - ~/work/research-loop/.loops/old-run
```

A hidden loop is still read and steered, and its page opens by its
address; it is left off the first page, the waiting tab and the figures in
the header, and the `hidden` chip on the first page lists it. A loop that
stalled or failed and has written nothing for 14 days is not hidden: it
stays listed, marked old, and no longer counts as needing a look.

## Where the board sends a message

Absent by default: without it the board sends nothing anywhere. With it,
a running board posts one message to the address when a loop of a watched
repository asks a question, when a question ran out to its default, and
when a loop fails, goes quiet, reaches a cap, stops short of its goal or
ends. [Setup, section 6](../setup.md#6-be-told-when-a-loop-needs-you)
says what a message holds and which receivers take it.

The section is read from your own config only:
`~/.config/loopcaptain/config.yaml`, or the file `LOOPCAPTAIN_CONFIG`
names. A `notify:` key in a `loopcaptain.local.yaml` is not read, and
`serve` and `loopcaptain notify` say so with the file's name: that file
lies in the folder the board starts in, where a repository could ship it
and so choose where the words of your loops go.

```yaml
notify:
  url: https://push.example/your-topic   # the one address; treat it as a password
  format: text      # text (default): the message is the body. json: {"text": "<message>"}
  text: full        # full (default), or minimal: no word a loop wrote
  done: true        # false: the end of a loop is not sent
```

| Key | Default | What it sets |
|---|---|---|
| `url` | none | where each message is POSTed: `https`, or `http` for this machine only (`127.0.0.1`, `localhost`); a name and password in the address are sent as HTTP basic authentication; an `@` anywhere after the host is refused, write it `%40` |
| `format` | `text` | `text`: the message as the request's body, `text/plain`. `json`: `{"text": "<message>"}`, `application/json`, with `&`, `<` and `>` escaped and `@everyone`, `@here`, `@channel`, `@all` broken, since a chat reads the text as markup; nothing else is changed, so an address a loop writes, bare or as a Markdown link, may still be clickable in the chat |
| `text` | `full` | `full`: the loop's title, the question, its options, default and deadline, a round's summary. `minimal`: the loop's id, the repository, what happened and the board's address, nothing a loop wrote |
| `done` | `true` | whether a loop that ends `done` is sent |

The setting is read again every few seconds, so it takes effect without a
restart. `loopcaptain notify` shows it with the address cut to its host,
`loopcaptain notify --test` sends one test message. `watch`, `unwatch`,
`hide` and `unhide` keep the section, and the file's mode. Since the
address is a password, let only your account read the file:
`chmod 600 ~/.config/loopcaptain/config.yaml`.

## Who hears from the board on Telegram

The `telegram:` section, which `loopcaptain telegram` uses, is read from
your own config only too, and pairing writes there. A `telegram:` key in a
`loopcaptain.local.yaml` is not read, and the command says so with the
file's name. [Setup, section 7](../setup.md#7-messages-on-your-phone) says
what the section holds.

## Environment

| Variable | Default | What it sets |
|---|---|---|
| `LOOPCAPTAIN_CONFIG` | see above | the config file |
| `LOOPCAPTAIN_STATE` | `$XDG_STATE_HOME/loopcaptain`, else `~/.local/state/loopcaptain` | records and logs of loops the board started, the confirmed start commands, which messages were sent to the `notify` address; a second board on the machine may share it, each sees what the other started and what the other sent; two boards that look at the same moment may, rarely, both send one message |
| `LOOPCAPTAIN_INBOX_KEY` | `~/.config/loopcaptain/inbox.key` | where the board's keys are: this file is the one key of earlier versions, and `board.key` and `keys/` lie beside it; the helper finds its loop's key from the same name |
| `LOOPCAPTAIN_TELEGRAM_TOKEN` | none | the token of the bot `loopcaptain telegram` speaks through; read from the environment only, never written to a file or a log, and not passed to a started loop |
| `LOOPCAPTAIN_MCP_ROOTS` | none | more folders, separated by `:`, under which the MCP tools may write |
