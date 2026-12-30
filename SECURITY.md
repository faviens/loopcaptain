<!-- The site's copy, docs/security.md, takes the parts between these marks and draws the pictures from its own folder. -->
<!-- --8<-- [start:head] -->
# Security

## Threat model

How a browser gets into the board, and how an answer, a stop or a start
reaches a loop:

<!-- --8<-- [end:head] -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/entry-dark.svg">
  <img alt="How a browser gets into the board: loopcaptain serve prints an address with a new key; opening it once sets a cookie of its own and leads on to the page; every request after passes the host check, the cookie and, for a form, the token, and only the entry and the static files are open without the cookie." src="docs/assets/entry-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/steer-dark.svg">
  <img alt="How steering reaches a loop: an answer or a stop is appended to the loop's inbox.jsonl as a line signed with that loop's own key, which the loop's helper checks before it acts; Start runs the loop's own commands.start without a shell, with a minimal environment that says where the keys are, and keeps its records in the state folder." src="docs/assets/steer-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/keys-dark.svg">
  <img alt="Who holds which key: the board makes a key for each loop folder from its secret and puts each in a file of its own; an answer for loop two is signed with loop two's key and taken; a stop that loop two signs for loop one with the one key it holds reads there as signed False." src="docs/assets/keys-light.svg">
</picture>

<!-- --8<-- [start:model] -->
1. **Trusted:** the person at the board, the board's own config
   (`loopcaptain.local.yaml` or `~/.config/loopcaptain/config.yaml`) and its
   state folder. The state folder holds which start commands were ticked
   and which processes the board started; it is the person's own
   (`$XDG_STATE_HOME/loopcaptain`, else `~/.local/state/loopcaptain`, or
   the folder `LOOPCAPTAIN_STATE` names), never a folder inside the place
   the board is started from, and its files are readable by the user only.
2. **Not trusted:** every file in a watched repository. A loop's
   `loop.json`, `events.jsonl` and any file a loop links to may be written
   by an agent. The board reads them bounded, follows no symbolic link in
   `.loops/`, and renders content only as escaped text or Markdown
   without HTML.
   Each repository and each loop is a boundary: one the board cannot
   enter, read or make sense of is named with the reason and left out,
   and every other loop stays readable and steerable.
3. **The file viewer:** it opens only text files that a loop names: in
   its `loop.json`, in its events, or as an argument of its start command,
   and the loop's own three files. Any other file of a watched repository
   is not opened, whatever its name, and nothing outside the repository
   is. It never shows `.git`; of git's own files the board reads only the
   branch's name and which repository a worktree belongs to, from disk,
   without running `git`. Of the files a loop names, the viewer still
   refuses a block-list of names under which tools commonly keep keys,
   tokens and passwords (`PRIVATE_PARTS` and `PRIVATE_PATTERNS` in
   `src/loopcaptain/board/files.py`). A loop decides what it names: one
   that names a config file with a password in it has that file shown.
   Watch only repositories whose loops you would let read their text
   files to you.
4. **The one command it runs:** `commands.start` of a loop's `loop.json`,
   when the person presses Start, split into arguments with no shell, with
   only `PATH`, `HOME`, `LANG` and `TERM` from the board's environment,
   and `LOOPCAPTAIN_INBOX_KEY` saying where the board's keys are. The
   first start of a command for a loop needs a tick; a command with
   characters that do not show is never started, and the page names a
   script that changed since the last start. Do not put a
   folder of repositories you have not read under `roots:`.
5. **The inbox:** the board signs every line it writes with a key of that
   loop alone, naming the loop, so a loop can tell the person from an
   agent that writes files in its repository. The keys are files in
   `~/.config/loopcaptain/`: `board.key`, the secret every loop's key is
   made from, which the board reads and, when it is run, the Telegram
   bridge (item 9), and `keys/`, one file per loop folder, which that
   loop reads. A loop that holds its key can sign for
   its own inbox and for no other loop's. The board's own status ignores
   a line whose signature fails. `inbox.key`, the one key of earlier
   versions, still signs a second mark, `sig`, for loops with a helper
   pasted from an earlier text: whoever holds it can deceive such a loop,
   and no other loop and not the board. The board takes a line under
   that key as its own only if the inbox already held it when the board
   first made the loop's key; the date a line claims counts for nothing.
   A process with the user's full file access can read all of these too.
6. **The network:** the board listens on `127.0.0.1` only and answers only
   to its own host name and the names given with `--host-name`, for a
   proxy on this machine such as `tailscale serve`. Every device that
   reaches such a name can ask the board, and one that enters (item 7)
   can do all the board does: read the pages, answer, pause, stop, and press
   Start, which runs the loop's declared start command on the laptop.
   Give `--host-name` only a name that a private network of your own
   devices reaches. Never expose it publicly (`tailscale funnel`, a
   public tunnel or a forwarded port): the entry key would then be all
   that stands between the internet and a command on your machine. No
   page loads anything from another origin. By itself the board sends
   nothing off the machine. Two settings of the person's make it send;
   the Telegram bridge is a process of its own (item 9).
   With `--host-name`, the pages, and what they show of the watched
   repositories, go to the devices let in under `--host-name`, through
   that proxy, and nowhere else. With an address under `notify:`,
   messages go to that address. It is read from the person's own config
   only (`~/.config/loopcaptain/config.yaml`, or the file
   `LOOPCAPTAIN_CONFIG` names), not from a `loopcaptain.local.yaml`,
   which a repository could ship. That address is the one place the
   board calls of its own accord, and only while `serve` runs: one
   POST per message when a
   watched loop asks, when a question ran out, and when a loop fails,
   goes quiet, reaches a cap, stops short or ends. Only `http` and
   `https` addresses are taken, `https` for every host but this machine;
   no redirect is followed, every request has a timeout, and nothing is
   taken back from the answer. The address may itself be a secret, as a
   webhook's is: the board never logs or prints it and puts it on no
   page, a failure is named by its kind, and `loopcaptain notify` shows
   the host alone. Whoever can read the config can read the address.
   A message carries words a loop wrote, which an agent may have chosen:
   the loop's title, a question with its options and default, a round's
   summary. They go out as plain text of bounded length, without
   characters that do not show, to the receiver the person chose. With
   `format: json`, which chat webhooks read as markup, `&`, `<` and `>`
   in the message are escaped and `@everyone`, `@here`, `@channel` and
   `@all` are broken by a blank that does not show, so a loop's words
   cannot use the markup written with those characters or call everyone
   by those four words. Nothing else is changed: an address a loop
   writes, bare or as a Markdown link, may still be clickable in the
   receiving chat, and a mention written another way still calls. With
   `format: text` the words go as they are, and a receiver that renders
   links or markup renders them.
   `text: minimal` sends only the loop's id, the repository's folder
   name, what happened and the board's address for the loop. What was
   sent is remembered in the state folder as digests, naming no loop.
7. **Who may use it:** every request, reading a page included, needs the
   session cookie that the address printed by `loopcaptain serve` sets;
   only the stylesheet, the script and the font are served without it.
   Each start makes a new key, kept in the board's memory only, so an
   address or a cookie from an earlier start is refused. Every form also
   carries a per-process token. The printed address works once: it lets
   one browser in, which stays in while that board runs, and is refused
   after that. Once it has been opened, a copy left in a history, a
   scrollback or a transcript lets nobody in. An address that was never
   opened stays valid until that board stops; nothing else expires it,
   so such a copy lets in the first browser that opens it on a host the
   board answers to. Another browser needs a restart of `serve`. A name
   given with `--host-name` has a session of its own: `serve` prints a
   second address with a key of its own, which lets one browser in
   under that name; its cookie is marked `Secure`. The key and the
   cookie of one host are refused on the other. The named host's
   address travels from the terminal to the other device by hand;
   whoever reads it first on the way and reaches the name gets in
   instead. Printed and not opened, it stays valid in the same way:
   open it on your device soon after the start, or stop the board.
8. **What that does not cover:** a process that runs as you and can read
   your terminal, your browser's cookie store or the board's memory can
   get in, as it can read the watched repositories and the board's keys
   directly. The boundary is between you and everything else that can
   reach the port: other accounts on the machine, a container on the host
   network, a forwarded port, a process confined to its own folder.
   A browser sends a cookie for `127.0.0.1` to every port there, so
   another web server on `127.0.0.1` that you open in the same browser
   receives the board's cookie while that board runs; the cookie, like the
   key, changes at each start.
9. **Telegram, only when turned on:** nothing is sent to Telegram
   unless `loopcaptain telegram` is run. That process, the bridge, is
   separate from `serve` and from the `notify` address of item 6. It sends a message to the chats in
   `telegram.chats` when a loop needs the person, and asks Telegram for
   presses and replies; Telegram never calls in.
   **What leaves:** Telegram can read every message. With
   `text: minimal`, the default, a message carries the loop's title,
   the repository's folder name, the round, the status, a deadline and,
   with `board_url`, a link holding the loop's id. The title comes from
   `loop.json` and the names from the repository, so whoever writes
   those files chooses these words: minimal keeps the question, its
   choices, its default and the loop's last line on the machine, not
   every text a loop controls. `text: full` sends those too, the
   labels of the choices as buttons.
   **What comes in:** a press or a reply is taken only from a private
   chat listed in `telegram.chats`; a group's id is refused in the
   config. The section is read from the person's own config only, as
   `notify:` is (item 6), not from a `loopcaptain.local.yaml`, which a
   repository could ship. It ends in the same checked, signed inbox line as the
   board's forms, and nothing from a chat can start a loop. Whoever
   holds that Telegram account, or the bot's token, can answer and
   stop loops; a chat is added only after the person at the terminal
   has seen who sent the pairing code and typed `yes`. A chat taken
   off `telegram.chats` is told and heard no longer within one pass
   of the bridge, about half a minute, without a restart. While the
   config cannot be read, the bridge sends and accepts nothing.
   **What the bridge holds:** to sign those lines it reads `board.key`
   and writes the loops' keys, as the board does, so the bridge
   process holds the board's signing key material for as long as it
   runs. The bot token comes from `LOOPCAPTAIN_TELEGRAM_TOKEN`, is
   never written to a file, a log or an error message, and is not
   passed to a started loop. What the bridge remembers (which button
   means what, what was sent) is in `telegram.json` in the state
   folder, readable by the user only.
10. **Other machines, only when named:** nothing contacts another
    machine until the person names one (`loopcaptain machines add`) and
    runs `loopcaptain machines sync`. The names are read from the person's
    own config only, as the `notify` address is. The sync is a process of
    its own: the board still runs nothing but `commands.start` and makes
    no connection. For each named machine the sync runs the system's
    `ssh`, with the person's own `~/.ssh/config`, keys and agent, never
    with a prompt (`BatchMode`), and keeps no credential. The command
    line is the same for every machine and every request: of the machine
    it holds the name, which must be a plain host name with or without a
    user, and of a loop or an answer it holds nothing. What a loop wrote
    and what the person sent travel as JSON on standard input. On the
    machine the command asks your login shell there for its `PATH`, so
    that a loop started from here finds the tools it finds in a terminal
    there; your shell's profile runs for that, as at every login.
    The other machine answers through `loopcaptain far-end`. It hands
    out the loops of the repositories its own config watches and no
    other folder: their three files and, of the other files, those a
    loop names that its own board would show. For a loop it started
    it also hands out the last lines that process printed, as its own
    board shows them. A request names a loop by
    the repository key and loop id that machine handed out, never by a
    path. Whoever may run `far-end` there may already write the inbox
    and read the keys, being that user; it grants nothing new.
    What a machine sends is not trusted: a repository key, a loop id or
    a file path that would leave the machine's folder of copies is left
    out and named, a reply over 64 MB is not read, and a call ends after
    60 seconds. The copies lie in the state folder, the user's alone.
    Their text is shown as a local loop's is, and nothing in a copy is
    ever run on this machine: the runner refuses a copy whatever route
    asks. Start for a loop on another machine is carried to that machine
    and runs there, the declared command only, and only while it is
    still the text the person read. A Start is sent once: one the
    machine did not answer is not sent again, since the command may have
    started, and one that waited two minutes for a sync is not sent at
    all. The board's note that a file the command names changed covers
    the copied text files only; a script without a text suffix that
    changed on the machine is not noticed here. A line for the inbox is signed anew
    on the machine the loop runs on, with that machine's key, and a
    copy's inbox is trusted as that machine judges it.
    A machine you name is one whose loop text you are willing to read
    and whose `ssh` login you already hold. A machine that is taken over
    can show false loops and questions; it cannot start anything here.

## Reporting a vulnerability

Report privately through the repository's security advisories:
`https://github.com/faviens/loopcaptain/security/advisories/new`. Please do not open a public
issue. Expect an answer within a week.
<!-- --8<-- [end:model] -->
