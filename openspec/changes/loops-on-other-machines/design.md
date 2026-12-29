# Design

## Context

See proposal.md, Why. What shapes the approach:

- The board reads folders. Every page, the notifier, `status` and the
  Telegram bridge reach a loop through a path (`board/discover.py`).
- The board runs one thing, `commands.start` of a local loop
  (`AGENTS.md`, rule 5), and sends nothing off the machine by itself
  (`SECURITY.md`, item 6).
- A line of the inbox is signed with a key made from the board's secret
  and the loop folder's place (`protocol/signing.py`). A loop on another
  machine can only check a line signed with that machine's secret.
- `docs/ARCHITECTURE.md` section 2 rejected a server the loops post to,
  and section 10 says "no cloud, no login".

## Goals / Non-Goals

**Goals:**

- One board, one first page, for the loops of about five machines.
- Nothing listens on the other machines and no credential is kept: the
  person's `ssh` setup is the only way in.
- Every existing reader of loops (pages, notifier, `status`, Telegram)
  shows loops of other machines without code of its own.
- A loop on another machine checks an answer exactly as it does today.

**Non-Goals:**

- Live streaming: a loop is seen a few seconds late, as often as the sync
  asks.
- Many users, or a board shared between people.
- Making `ssh` work: keys, agents and jump hosts are the person's own
  `~/.ssh/config`.

## Approaches

1. **A board on every machine, tunnelled.** Works today, builds nothing.
   Five boards and five pages: the problem as stated.
2. **Mount each machine's folders (sshfs) and watch the mounts.** Builds
   nothing. Start would run a machine's command on the laptop, liveness
   would be read from the laptop's process table, and the loop could not
   check a signature made with the laptop's key.
3. **The first board asks the other boards over HTTP.** Needs a board, a
   port and a way in on every machine, and a second kind of access beside
   the browser's cookie. The board would call out to other hosts on every
   page.
4. **Each machine pushes to the first board.** A server the loops post
   to, rejected in `docs/ARCHITECTURE.md` section 2.
5. **A sync process copies each machine's loop files over `ssh` and
   carries the person's lines back (chosen).** The files stay the
   protocol; the board reads a folder as before; the only new traffic is
   `ssh`, started by a command the person runs; the other machine runs
   the same `loopcaptain`, so starting, signing and the rules about files
   are the code that is already tested.

## Decisions

1. **A copy per machine in the state folder.** `machines sync` writes
   `<state>/machines/<name>/repos/<key>/.loops/<loop>/` with the three
   files of each loop, and `<state>/machines/<name>/machine.json` with
   what a folder cannot say: when the machine last answered, each
   repository's path and branch there, each loop's untrusted line ids and
   the process its machine started. The board adds every
   `<state>/machines/<name>/repos` of a machine named in the person's own
   config to the folders it surveys. A repository under it carries the
   machine's name (`Repo.machine`). Rejected: a second reader beside the
   file reader, which every page, the notifier and `status` would each
   have to learn.
2. **One command on the other machine, `loopcaptain far-end`.** It reads
   one JSON request on standard input and writes one JSON reply. The
   command line the sync runs is constant:
   `ssh -o BatchMode=yes -o ConnectTimeout=10 -- <name> <far command>`,
   where the far command is one fixed text that puts `~/.local/bin`, the
   place `uv tool install` writes to, on the path and runs
   `loopcaptain far-end`.
   Whatever a loop or a browser wrote travels as JSON on standard input
   and never as an argument. Requests: `pull`, `deliver`, `start`, `end`,
   each with `version: 1`. A reply is `{"ok": true, ...}` or
   `{"ok": false, "error": "..."}`. Rejected: `rsync` or `tar` over
   `ssh`, which copy files and cannot sign, start, or tell which files a
   loop names; a long-running service on the machine, which is a thing to
   keep alive.
3. **The machine decides what it hands out.** `far-end` serves the
   repositories of that machine's own config, as its own board would
   (`find_repos`, `loops_of`). A request names a loop by the repository
   key and loop id that machine handed out, never by a path, so the first
   machine names no folder of another machine.
4. **`pull` sends the log's tail.** The request carries, per loop, the
   size and SHA-256 of the copy's `events.jsonl`. Where the machine's
   file starts with those bytes it sends what follows, cut at the last
   complete line; else the whole file. `loop.json` and `inbox.jsonl` are
   small and sent whole. A reply over 64 MB, or a call over 60 seconds,
   fails that machine's turn and the next turn asks again.
5. **The inbox of a copy is merged, never replaced.** The board appends
   its signed line to the copy's `inbox.jsonl` as to any inbox. The sync
   sends every line of the copy that the machine's inbox lacks
   (`deliver`), and appends to the copy every line of the machine's inbox
   the copy lacks, matched by `id`. An inbox only grows, so the union is
   the merge, and no writer ever rewrites a file another may be appending
   to. `deliver` is safe to repeat: a line whose id is there is skipped.
6. **A line is signed again where the loop runs.** `far-end deliver`
   strips the marks of an entry, signs it with its own machine's keys for
   the real loop folder and appends it. The loop there reads
   `signed: true` as for a line of a local board. Being able to run
   `far-end` on the machine is the authority to do so: whoever can `ssh`
   in as the user can write the inbox and read the keys anyway.
7. **Trust in a copy's inbox is the machine's verdict.** `pull` returns
   the ids the machine's own board would not trust (`untrusted_ids`
   there). For a copy the board uses that list, and counts a line the
   machine does not hold yet as its own: the copy lies in the person's
   private state folder, where no watched agent writes. The first
   machine's key says nothing about a line signed elsewhere.
8. **Start and End are requests the sync carries.** For a copy, the Start
   route checks what it checks today (the command the person saw, the
   tick, the files' mark) and then writes a request file
   `<state>/machines/<name>/requests/<id>.json` in place of starting a
   process. The sync sends it as `start` with the command text; the
   machine starts through its own `Runner` only if its `loop.json` still
   declares that text, and replies with the pid or the reason. The result
   is kept in `machine.json` and shown on the loop's page. `Runner.start`
   and `Runner.kill` refuse a repository that carries a machine's name,
   whatever route asks: the guard is in the one function that starts a
   process. The tick is kept by the first machine, for the copy's path;
   the other machine was told to start by its user and asks for no
   second tick.
9. **Liveness comes from the machine.** `pull` returns the process its
   `Runner` recorded for each loop and whether it is alive.
   `views_as_shown` takes that for a copy where it reads the local record
   for a local loop.
10. **Named files are copied under the board's own rules.** `pull`
    returns, per loop, the files the loop names that the machine's board
    would show (`files_of`, text only, never a private name, each within
    the size limit), skipping those whose SHA-256 the request already
    names, and the full list of names so that a file gone there is removed
    here.
11. **Everything a machine sends is untrusted.** A repository key passes
    `safe_key`, a loop id must be a valid loop id, a file path goes
    through the board's `inside` check against the copy's root. An entry
    that fails is left out and named in `machine.json`.
12. **A process of its own.** `machines sync` runs until interrupted,
    asks each machine every few seconds (`--every`, default 5; `--once`
    for one turn), one machine after another failing alone. `serve` does
    not start it: the board keeps running nothing but `commands.start`.
    Rejected for now: a thread inside `serve`, which would make the board
    process run `ssh`; it stays a later decision of its own.
13. **Machines are named in the person's own config only.** A
    `machines:` list of names, read through `own_config()` as the
    `notify:` address is: a config a checkout ships cannot make the sync
    contact a host. A name matches `[A-Za-z0-9][A-Za-z0-9._-]*`,
    optionally `user@` before it.
14. **The words.** The interface says "machine": "this machine" for local
    loops, the name as written for the others. The machine's name is shown
    only when at least one machine is named, so a board without machines
    looks as it does today.

## Risks / Trade-offs

- [Clocks differ between machines] → "running" needs a line in the last
  45 minutes by the first machine's clock; a skew of minutes does not
  matter, and `machine.json` keeps the machine's own time for a later
  notice.
- [A long `events.jsonl` on a slow link] → only the tail travels after
  the first turn.
- [A new `ssh` connection per machine per turn] → said in the docs:
  `ControlMaster` in `~/.ssh/config` makes a turn cheap.
- [The other machine runs an older `loopcaptain` without `far-end`] →
  the turn fails with "install loopcaptain X or later there", shown on
  the first page.
- [Start arrives late or twice] → a request is deleted before it is
  sent, so it is sent once: a reply lost on the way must not run the
  command a second time. The page then says to look at the loop and
  press Start again. A request that waited two minutes for a sync is
  dropped unsent.
- [A machine's first reply holds every log in full] → one reply carries
  at most 16 MB of log text over all loops, cut at a line; the rest
  follows with the next turns.
- [A machine stops listing a loop for one turn] → a copy whose inbox
  holds a line of the last day that was not delivered is kept.
- [The board's "changed since the last start" note] → it covers the
  copied text files only; the far end compares the command text and not
  the files, which is said in `SECURITY.md`.
- [A compromised machine sends hostile loop files] → the same position
  as a hostile watched repository: text is shown, nothing of it runs
  locally, and no name from it leaves the copy's folder.

## Migration Plan

Nothing to migrate: without a `machines:` list nothing changes. Removing
a machine stops showing its loops; its copy stays in the state folder
until `loopcaptain machines remove <name> --forget` deletes it.

## Open Questions

- Whether `serve` should start the sync itself, so one command is enough.
  It changes rule 5 of `AGENTS.md` and item 6 of `SECURITY.md` and no
  requirement of this change.
