---
title: "The board: a local dashboard for agent loops"
description: "The local dashboard: its pages, where to look first, how to answer, stop and start a loop, and what each status means."
---

# The board

A local web page, on 127.0.0.1 only, that reads every watched loop's files
on each request. It keeps no state of its own besides its key and the
records of what it started.

![The board's front page with eight invented loops in four projects: one waits for an answer, two run, one stalled and one failed are marked, each with its rounds, open findings, time and cost.](assets/screenshot-overview.webp)

The pictures on this page show invented loops.

## Pages

1. **Loops.** Every loop, grouped by repository, with status, rounds
   against the cap, the latest rounds as a strip, open findings, time,
   cost and the tokens it reported, against its token cap where it has
   one. Under a loop's title stands what it works toward, one line each:
   the first line of its goal, and what its last finished round said
   comes next; a longer text ends in an ellipsis and shows when the
   pointer rests on it, up to 300 characters of it. Filter by text or
   status; finished loops fold away. The "Waiting for you" tab holds every
   question, with buttons where the loop offers options.
2. **One loop**, in tabs, each with its own address:
   1. *Overview*: key figures, bars against the caps, a line per measure
      ("is it converging"), signs of no progress, the steering card, the
      brief and the graph of a round.
   2. *Rounds*: every round against every step; the round you pick, with
      each step's summary, findings, cost, retries, errors and file, the
      commit it made (its first characters; select it to copy all of it)
      and the checks it ran, each with its result and its evidence.
   3. *Open findings*: what the last reviewed round left open.
   4. *Items*: what the loop evaluates, item by kind of check.
   5. *What you sent*: every inbox line, whether the loop took it, and
      whether this board wrote it.
3. **Connect a loop.** The two prompts, the standard, and the MCP line for
   the agent you pick.

![One loop: key figures, rounds against the cap, and a line per measure showing whether it converges.](assets/screenshot-loop.webp){ width="49%" }
![The rounds of one loop: every round against every step, and one round with what each step did, found and cost.](assets/screenshot-rounds.webp){ width="49%" }

![Open findings of one loop: what the last reviewed round left open, by reviewer.](assets/screenshot-findings.webp){ width="49%" }
![Waiting for you: a loop's question with two answer buttons and a box for your own words.](assets/screenshot-waiting.webp){ width="49%" }

## Where to look first

1. The tiles at the top count what waits for your answer, what runs, and
   what stalled or failed; a tile takes colour only when its count is not
   zero.
2. Every row carries a stripe in its status colour, and a row that needs
   you (a question, a failure) is tinted.
3. Beside the round count, a square per round: darker for more findings
   left open, a green dot for none, a ring while it runs.

## Steering

1. **Answer or note.** Appends a signed `reply` to the loop's
   `inbox.jsonl`; the loop reads it at its next round.
2. **Stop.** Appends a signed `stop`; the loop finishes its round and ends.
   Offered only where the loop may still start a round.
3. **Pause and Resume.** Pause appends a signed `pause`; a loop that
   honours it finishes its step and stands still, and shows as `paused`
   once it has taken the line, for as long as it writes a heartbeat now
   and then: silent for 45 minutes, it reads as stalled or idle again. Until then the page says the pause waits to
   be taken. Resume appends a signed `resume` and the loop goes on; sent
   before the loop took the pause, it takes the pause back. Stop still
   ends a paused loop. Pause is not offered for an idle loop that wrote
   no line in the last 45 minutes: nothing runs that would take it, and
   the next start would stand still at once.
4. **Start.** Runs the `commands.start` the loop's own `loop.json` names, in
   its repository, without a shell, with only `PATH`, `HOME`, `LANG` and `TERM` from
   the board's environment, and `LOOPCAPTAIN_INBOX_KEY` saying where the board's keys
   are; the loop reads the key of its own folder there and is handed none. The first start of a command for a loop asks for a tick, and the page says when a
   script the command names changed since the board last started it.
5. **End the process now.** Only for a process the board started.

## Statuses

`new`, `running`, `sleeping` (said when it is back), `stalled` (a round
went silent), `paused` (took your pause and says it is alive, until you send Resume),
`waiting` (for you), `idle`, `done`, `stopped`, `capped`, `failed`. Status is derived from the lines on every request, never stored.
