---
title: "Put a goal session or a timed loop of a coding agent on the board"
description: "Show a Claude Code or Codex goal session on the board without a script: one Stop hook reports each turn as a round and hands your answers back."
---

# Put a goal session on the board

A goal session is a session of a coding agent that keeps working turn
after turn until a condition holds: Claude Code's `/goal`, Codex's
`/goal`, or any session you leave running. It has no script to put
`emit` into. One line in the agent's hook settings does it instead: the
agent runs `loopcaptain hook stop` each time a turn ends.

## The settings

`loopcaptain hook-config <agent>` prints the block for one agent. Run from
a checkout of the repository, it prints the command of that checkout.

Claude Code:

```text
# .claude/settings.json in the repository, or ~/.claude/settings.json for every one
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "loopcaptain hook stop || exit 0"
          }
        ]
      }
    ]
  }
}
```

Codex:

```text
# ~/.codex/config.toml
[[hooks.Stop]]

[[hooks.Stop.hooks]]
type = "command"
command = "loopcaptain hook stop || exit 0"
```

Codex also reads the JSON block above from a `hooks.json` beside its
`config.toml`, and runs a new hook only once you have trusted it.

Then show the repository on the board, once:

```bash
loopcaptain watch <repository>
```

Keep the `|| exit 0`. Both agents hand the line to a shell (Codex runs
`$SHELL -lc`, and the commands in Claude Code's hooks guide are shell
text), and a Stop hook that exits with code 2 makes the agent go on, with
standard error as its instruction, at the end of every turn. The command
itself always exits 0; the ending covers what happens before it runs: a
`loopcaptain` that is not on the `PATH`, an installed release from before
this command, a checkout that was moved. A hook handler written as a
command with an `args` list is not run through a shell and has no such
cover.

Three flags, all optional, go after `stop` and before `||`:

| Flag | Sets |
|---|---|
| `--loop <id>` | the loop's id. Without it every session is a loop of its own, `session-<session id>` |
| `--title <text>` | the loop's title, written with the first turn. Without it, `Agent session <session id>` |
| `--goal <text>` | the loop's goal, written with the first turn |

With `--loop`, every session in that repository counts on in one loop,
one after the other. Use it for a repository where one session runs at a
time. Two sessions whose turns end at the same moment would both read
the same last round and both write the next number, since nothing locks
a loop's log between the read and the write; the board then shows one
round where two turns ended. A note, a stop or a pause you send can
then be handed to both, since each reads the inbox before the other has
marked it read. For sessions that run side by side, leave
`--loop` out: each is a loop of its own.
Put the flags in a repository's own settings, since settings for every
repository would give them all one title.

## What shows on the board

1. **A loop per session**, in the repository the session was started
   in: the folder that holds `.git`, at or above the project folder the
   agent names. Claude Code names it in `CLAUDE_PROJECT_DIR`, so a
   session that changes into another repository stays one loop. Codex
   names none for a hook; there the hook goes by the working folder of
   the turn, and a session that changes repository starts a second loop
   in the other one. The first turn writes `.loops/<loop-id>/loop.json`.
2. **A round per turn.** Each time the agent finishes responding, the hook
   writes the next round: its start, one step named `turn` with the
   session id and the model, and its end with the verdict `continue`.
   The round's summary is the first line of the agent's last message, cut
   to 200 characters.
3. **Between turns the loop reads as idle**, since its last round said
   `continue` and nothing is open.

**Git ignores these folders.** A loop folder the hook makes holds a
`.gitignore` with the one line `*`, so the session's id and the summaries
of its turns are not committed by a `git add` of the repository. To keep
a session's loop in the repository, delete that file. A folder that was
there before the first turn, such as one you made for `--loop`, gets no
such file and is tracked as it was.

The hook never opens the session's transcript. It names the transcript's
path on the step only where that file lies inside the repository.

## How an answer, a stop or a pause reaches the agent

Write a note on the loop's page, or press Stop or Pause. The board appends a signed
line to the loop's inbox, as for any loop. The hook reads the inbox at the
end of the next turn:

1. **A note or an answer** is handed to the agent as its next instruction.
   The hook prints `{"decision": "block", "reason": "..."}`, which both
   agents read as "do not stop yet, here is why", and the reason quotes
   what you sent: `The person says: Per seat, not per site.` The agent goes
   on with it in the same session.
2. **A stop** ends the turn. The hook prints `{"continue": false,
   "stopReason": "..."}` and writes the round as `stopped`, with the
   reason `person`. In Claude Code a hook that ends the turn pauses a
   goal; the goal stays set, and your next message takes it up again. A
   note that waits together with a stop is not handed to the agent: the
   stop's reason shows it to you.
3. **A pause** ends the turn the same way, with the round written as
   `continue`, not as stopped: the loop shows as `paused`, and the
   session sits idle. A note that waits together with a pause is shown
   to you in the pause's reason and stays unread: the agent gets it at
   the end of the first turn after the session goes on.
   The session goes on when it gets its next message. Claude Code's
   documentation says that a goal whose turn a hook ended is paused, with
   a notice starting `Goal paused`, and that sending a message starts the
   next turn at once. Codex reads the same answer as the end of the
   turn; how a goal there goes on afterwards is its own.
4. **Resume on the board does not wake an idle session.** The hook runs
   only when a turn ends, so a resume is taken at the end of the next
   turn and hands the agent nothing. Sent before the pause was taken, it
   takes the pause back and the agent never sees either. To continue a
   paused session, write to it in the agent; the round of that turn ends
   the paused state on the board.
5. **Each entry is handed on once.** The hook marks it read with
   `inbox_read`, so when it runs again while the agent acts on your note
   it finds nothing, prints nothing, and the turn ends. It never holds a
   session open by itself. An entry is marked read only when it is handed
   on, or shown to you with a stop: if the mark cannot be written, the
   entry waits for the next turn, and if the round cannot be written
   after it, the agent still gets it.

Only lines the board signed for this loop are handed on. A line anything
else wrote into the inbox is marked read and left out, and the hook says
so on standard error.

An answer waits until a turn ends. A session that sits at its prompt gets
it at the end of the next turn you start.

## A timed loop

Claude Code's `/loop` sends a prompt to the session again at an interval.
Each firing is a turn, and the same hook runs when it ends, so a timed
loop needs nothing more: every firing is a round. A stop from the board
ends the turn it arrives in. The schedule is the session's own and fires
again; cancel it in the session.

## If the hook cannot do its work

It exits 0 and prints nothing but one line on standard error: a board that
cannot be written to never costs a session a turn. To both agents an exit
code of 0 without output means no decision, and the turn ends as it would
without the hook. `loopcaptain validate <repository>` checks what the hook
wrote.

## Limits

1. **A round is a turn, not a step of your goal.** The hook sees that a
   turn ended, not what it was for.
2. **No cost.** Neither agent's Stop hook is told tokens or dollars, so
   the rounds carry none.
3. **The judge's verdict is not visible.** Whether the condition of a
   `/goal` was met is decided after the hook, by the agent's own
   evaluator. Every round says `continue`; the board never shows a goal
   session as `done`.
4. **A round has no duration.** The hook learns of a turn when it ends,
   so start and end carry one time.
5. **Start is not offered.** The board runs only a command a loop
   declares, and a session is started by you in the agent.
6. **Subagents are not reported.** The hook answers the Stop event of
   the main session only.
7. **A pause is shown for 45 minutes.** The hook runs when a turn ends
   and cannot say that a paused session is still there, so a loop it
   paused reads as `paused` for 45 minutes and as idle after that, which
   is what an agent at its prompt is. For the same reason Pause is
   offered on the session's page for 45 minutes after its last turn
   ended: a turn that runs longer writes no line the board could go by.
8. **One session at a time per loop id.** Sessions that share `--loop`
   and end a turn together can write the same round number twice, and
   both can be handed the same note.

Both agents were read on 2026-12-28: Claude Code from its hooks
reference, Codex from its source. Where a line fails, the agent's own
documentation wins.
