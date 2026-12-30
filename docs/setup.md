---
title: "Set up the board for your agent loops"
description: "Put the repositories that run agent loops on the board, find the loops that already report, and connect the ones that do not."
---

# Setup

How to set the board up for the loops on your machine: what to watch, how
to check a loop, how an agent session reports, and where to look when a
loop does not show.

## 1. Choose what the board watches

```bash
loopcaptain watch ~/projects --root     # every sub-folder with a .loops/ folder
loopcaptain watch ~/work/some-repo      # one repository
loopcaptain unwatch ~/work/some-repo
loopcaptain hide ~/work/some-repo old-run   # one loop off the first page; unhide brings it back
```

The commands edit `~/.config/loopcaptain/config.yaml`; you can edit it by
hand too, see [Configuration](reference/configuration.md). Worktrees of
one repository show once.

Every watched repository with a `.loops/` folder then appears on the
board's front page, grouped by repository:

![The board's front page with eight invented loops in four projects, each with its status, rounds, open findings, time and cost.](assets/screenshot-overview.webp)

!!! warning "Watch only repositories you have read"

    The board's Start button runs the command a loop declares in its own
    `loop.json`. A folder of repositories nobody has read does not belong
    on the board.

## 2. Check each loop

```bash
loopcaptain validate ~/work/some-repo          # problems and warnings in its .loops folders
loopcaptain doctor ~/work/some-repo <loop-id>  # with the loop running: does it take a stop?
```

`validate` reads; `doctor` sends a running loop a signed stop and passes
once the loop took it and ended.

## 3. Let agent sessions report

A loop with a script needs nothing installed. A loop that an agent
session drives reports through the MCP server:

```bash
loopcaptain mcp-config <agent>      # prints the line that adds the server to your agent
```

[Works with every agent](agents.md) lists each agent.

The board shows the same on its **Connect a loop** page: the two prompts
with a Copy button, and the line for the agent you pick.

![The board's Connect a loop page: two prompts to copy, and a row of agents to pick the MCP line for.](assets/screenshot-connect.webp)

## 4. Run the board

```bash
loopcaptain serve                   # prints the address to open, port 8484
loopcaptain serve --port 9000
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/entry-dark.svg">
  <img alt="How a browser gets into the board: loopcaptain serve prints an address with a new key; opening it once sets a cookie of its own and leads on to the page; every request after passes the host check, the cookie and, for a form, the token, and only the entry and the static files are open without the cookie." src="assets/entry-light.svg">
</picture>

1. The board binds to 127.0.0.1 and accepts requests only for that host.
   It has no login: `serve` prints one line with the address to open,
   the number of repositories it watches and the config it read. Opening
   that address sets a session cookie in that browser; a browser without
   it sees a page that says where the address is. The key in the address
   is new at every start, so after a restart open the new address.
2. A port that is taken stops `serve` with one line that says so; start
   it with `--port <other>`.
3. It reads the files again on every request and keeps no database. Stop
   it whenever you like; nothing is lost.
4. It runs only while you run it. To keep it up, leave it in a terminal
   or a terminal multiplexer.
5. Restart it after an upgrade.

## 5. On your phone

The board never listens beyond 127.0.0.1. To open it on a phone, let a
private network on this machine forward to it, such as
[Tailscale](https://tailscale.com) with Serve and HTTPS certificates
turned on for your tailnet, and Tailscale on the phone:

```bash
tailscale serve --bg http://127.0.0.1:8484
loopcaptain serve --host-name <machine>.<tailnet>.ts.net
```

1. `serve` then prints a second line in its terminal, the entry under
   that name with a key of its own:
   `https://<machine>.<tailnet>.ts.net/enter?key=...`. The board does
   not send it to the phone; you carry it there: copy it from the
   terminal into something only your own devices read (a shared
   clipboard, a note to yourself), or type it. Whoever opens it first
   on a device that reaches the name is the one let in.
2. Open it on the phone. It sets the session cookie there, and the
   phone can then do all the laptop can: read, answer, send a note, pause,
   stop, and press Start, which runs the loop's start command on the
   laptop. The name without the key shows only the page that says
   where the address is.
3. Each printed address works once and by itself: the first line lets
   the laptop's browser in, the second the phone's, and neither spends
   the other. A second phone, or the phone again after its cookie is
   gone, needs a restart of `serve`, which prints new addresses and
   locks every browser let in before. "Add to Home Screen" keeps the
   board one tap away only until then.
4. `--host-name` takes a plain name, no scheme, port or wildcard, and
   may be given more than once. Without it the board refuses the name.
   The proxy has to listen on port 443, the one `tailscale serve` uses
   by default: on any other port the browser sends the name with the
   port, which the board refuses.
5. Keep the name private. Only your tailnet's devices reach it, and
   each still needs the cookie, but anyone the machine is shared with
   there can try the address. Do not turn on `tailscale funnel` for
   the board: that puts it, and the Start button, on the internet.
6. The entry address expects HTTPS, as `tailscale serve` gives it: the
   phone's cookie is marked `Secure` and a browser does not keep it
   over plain HTTP.
7. A sleeping laptop has no board, on any device.

## 6. Be told when a loop needs you

Two things reach you away from the browser tab, and they can run side
by side. The `notify:` setting of this section only sends, one message
to any address that takes a POST, and you answer on the board; the
Telegram bot of section 7 also takes your answer back, through buttons
and replies, and needs a bot of your own.

The board can post a message to one address of yours, so a question
reaches you when the browser tab is closed. It is off until you set it,
in your own config file, `~/.config/loopcaptain/config.yaml` or the file
`LOOPCAPTAIN_CONFIG` names (a `notify:` key in a `loopcaptain.local.yaml`
is not read, so no repository can ship an address):

```yaml
notify:
  url: https://push.example/your-topic
```

```bash
loopcaptain notify            # what is set, the address cut to its host
loopcaptain notify --test     # sends one test message there
```

1. While `loopcaptain serve` runs, the address gets one message when a
   loop of a watched repository asks a question, when a question ran out
   to its default, and when a loop fails, goes quiet (stalled), reaches a
   cap, stops short of its goal or ends. Each is sent once: an answer
   causes no second message, and a loop that wakes and goes quiet again
   in the same round is not sent twice.
   While a loop is paused its question does not run out, so no message
   says that it did.
2. A message is a few lines of plain text. The first says which loop in
   which repository and what happened; then come the question, its
   options, its default and when the loop stops waiting; the last line is
   the loop's page on the board.

   ```text
   Market scan in research asks you
   Which market comes first?
   Options: Europe / Asia
   Without an answer: Europe, at 14:10 UTC
   http://127.0.0.1:8484/loop/research/scan
   ```

3. Not sent: what had already happened when the board started (open
   questions excepted), anything about a hidden loop or one that stalled
   weeks ago, and a stop you sent yourself. A failure or an end whose
   message had not arrived yet when the board was stopped counts as
   having happened before: the board that starts next does not send it.
   `serve` says on stopping, by Ctrl-C or by the signal `kill` and a
   service manager send, how many messages were not delivered.
4. Which receivers take it. With `format: text`, the default, the message
   is the body of the POST: a push service that reads a topic's address
   this way shows it as it is. With `format: json` the body is
   `{"text": "<message>"}`, which the incoming webhook of a chat
   service reads; a chat whose own webhook wants another shape may
   offer a second address that takes this one, which its documentation
   names. A receiver that wants another shape needs a small relay of
   your own in between; the board has one shape per format and no
   adapter per service.
5. The address is a password: whoever has it can post to your topic or
   channel, and on a public push service whoever knows the topic's name
   may be able to read what is sent to it. Pick a long random topic, or a
   server and a token of your own. The board never prints or logs the address.
6. A message holds text a loop wrote. With `format: json` the
   characters a chat's markup is written with are escaped and `@all`,
   `@everyone`, `@here` and `@channel` are broken; an address a loop
   writes may still be clickable in the chat. `text: minimal` leaves
   all of a loop's text out and sends the loop's id, the repository,
   what happened and the link. `done: false` leaves out the message for
   a loop that ends.
7. The link is the board's address on this machine, also where the
   board runs with `--host-name`: on a phone the message tells you to go
   to the laptop, or to the page you opened there under the board's name
   (section 5). A send that fails is
   tried again a few times over a quarter of an hour, then dropped and
   noted in the board's log; the board itself is never held up by it. A
   later try says what the setting says then, and is not made once the
   question was answered or withdrawn or the loop was hidden. At most
   20 messages of one loop wait at a time: a newer one takes the place
   of that loop's oldest. At most 100 wait in all: beyond that a newer
   one takes the place of the oldest of the loop with the most waiting,
   which may be another loop's.

## 7. Messages on your phone

`loopcaptain telegram` tells you on Telegram when a loop asks you
something, fails, goes silent or ends, and takes your answer back. It
calls Telegram and waits for replies; nothing on this machine listens.

1. Create a bot: message `@BotFather` in Telegram, send `/newbot`, keep
   the token it gives. Keep it in your password manager or keychain, not
   in a file in a repository.
2. Pair your chat, once:

   ```bash
   export LOOPCAPTAIN_TELEGRAM_TOKEN=<token>
   loopcaptain telegram --pair      # prints a code; send it to your bot
   ```

   The terminal then shows who sent the code, by name and chat id,
   and asks; only after `yes` does the chat id go into your own config
   (`~/.config/loopcaptain/config.yaml`, or the file `LOOPCAPTAIN_CONFIG`
   names) under `telegram.chats`. A `telegram:` key in a
   `loopcaptain.local.yaml` is not read, and the command says so: a
   repository could ship that file. Check that it is you: anyone who learns the bot's
   name can write to it. Only a private chat can pair, only listed
   private chats are heard, and a group's id (below 0) in the list is
   refused.
   Stop a running `loopcaptain telegram` before pairing (both would
   read the bot's updates) and start it again after.
3. Run it beside the board: `loopcaptain telegram`.

```yaml
telegram:
  chats: [123456789]
  text: minimal                          # or full
  board_url: https://<machine>.<tailnet>.ts.net
```

1. `text: minimal`, the default, sends the loop's title, repository,
   round and status, and a button to stop after this round. Telegram can
   read what a bot sends, so the question itself goes only with
   `text: full`, which adds its text and a button per choice, up to
   eight; where a question has more, the message says how many more are
   on the board. Reply to the message to answer a question without
   choices in words. A loop with several open questions
   gets a message for each. A question the loop waits for only so long
   names its deadline (in UTC) and, with `text: full`, what the loop
   goes on with; when the time passes unanswered, one more message
   says so.
2. `board_url`, with the board on your phone (section 5), puts a link to
   the loop's page in each message.
3. A press or a reply goes through the same checks as the board's forms
   and ends in the same signed inbox line. A loop can not be started from
   a chat. Send `/status` for every loop's status.
4. Each piece of news goes out once; it is tried again while no chat
   could be reached, for a day where you blocked the bot, so it still
   arrives after you unblock it. The first time it runs, the bridge tells only
   what waits for you at that moment (an open question, a step that
   needs you, a round that ended waiting for you), not every loop that
   failed, went silent or ended before; the same holds for a repository
   you start to watch later and for a loop you unhide. A repository taken
   off the board and watched again was seen before: you are told what its
   loops did meanwhile. A loop that goes silent,
   wakes and goes silent again in one round is told once for that
   round; what was sent is kept in
   `telegram.json` in the board's state folder
   (`~/.local/state/loopcaptain`, or the folder `LOOPCAPTAIN_STATE`
   names), wherever it is started from.

## 8. The key your answers are signed with

The board signs every line it writes into a loop's `inbox.jsonl` with a
key of that loop alone. The keys are files in the board's config folder,
never in a repository:

| File in `~/.config/loopcaptain/` | Holds | Read by |
|---|---|---|
| `board.key` | the secret every loop's key is made from, made when `serve` first starts | the board only |
| `keys/<name>.key` | the key of one loop folder; `<name>` is a digest of the folder's place | that loop, and the board |
| `keys/<name>.earlier` | the marks of the lines that loop's inbox held under the earlier key when its key was first made; nothing is added later | the board |
| `inbox.key` | the one key of earlier versions, still used for `sig` | a loop with a helper pasted before each loop had a key |

A loop stores no key. Its helper works out the name of its own file from
the place of its `.loops/<loop-id>/` folder and reads that file, so it
can refuse a stop or an answer the board did not write, and it cannot
sign for any other loop. The board writes a loop's file when it first
sees the loop, and before it starts it. A loop the board starts gets
`LOOPCAPTAIN_INBOX_KEY`, which says where the folder is and holds no key;
a loop you start yourself finds the default place. Moving a repository
gives its loops new keys: answers sent before the move then read as not
from the board.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/keys-dark.svg">
  <img alt="Who holds which key: the board makes a key for each loop folder from its secret and puts each in a file of its own; an answer for loop two is signed with loop two's key and taken; a stop that loop two signs for loop one with the one key it holds reads there as signed False." src="assets/keys-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/steer-dark.svg">
  <img alt="How steering reaches a loop: an answer or a stop is appended to the loop's inbox.jsonl as a line signed with that loop's own key, which the loop's helper checks before it acts; Start runs the loop's own commands.start without a shell, with a minimal environment that says where the keys are, and keeps its records in the state folder." src="assets/steer-light.svg">
</picture>

## When a loop does not show

| What you see | Likely cause | Check |
|---|---|---|
| The repository is missing | it is not watched, or has no `.loops/` folder | `loopcaptain watch <repository>`, then reload |
| The loop shows as unreadable | `loop.json` does not follow the protocol | `loopcaptain validate <repository>` |
| `stalled` | a round is open and no line arrived for 45 minutes | the loop's own log; a loop that sleeps says so with `next_at` |
| Start is not offered | the loop declares no `commands.start` | its `loop.json` |
| Your answer is not taken | the loop does not read its inbox, or refuses an unsigned line | `loopcaptain doctor <repository> <loop-id>` |
| `serve` says the port cannot be used | another board, or another program on that port | `loopcaptain serve --port <other>` |
