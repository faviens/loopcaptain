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

## Environment

| Variable | Default | What it sets |
|---|---|---|
| `LOOPCAPTAIN_CONFIG` | see above | the config file |
| `LOOPCAPTAIN_STATE` | `$XDG_STATE_HOME/loopcaptain`, else `~/.local/state/loopcaptain` | records and logs of loops the board started, the confirmed start commands; a second board on the machine may share it, each sees what the other started |
| `LOOPCAPTAIN_INBOX_KEY` | `~/.config/loopcaptain/inbox.key` | where the board's keys are: this file is the one key of earlier versions, and `board.key` and `keys/` lie beside it; the helper finds its loop's key from the same name |
| `LOOPCAPTAIN_TELEGRAM_TOKEN` | none | the token of the bot `loopcaptain telegram` speaks through; read from the environment only, never written to a file or a log, and not passed to a started loop |
| `LOOPCAPTAIN_MCP_ROOTS` | none | more folders, separated by `:`, under which the MCP tools may write |
