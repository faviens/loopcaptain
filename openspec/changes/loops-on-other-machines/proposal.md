# Proposal

## Why

The board shows the loops of the machine it runs on. A person whose loops
run on a laptop, a few virtual machines and a server has to run a board on
each, open each through its own tunnel, and look at five pages to learn
which loop needs them. The first page exists to show the one thing that
needs the person; split over five boards it cannot.

## What Changes

- One board shows the loops of every machine the person names. Each loop
  says which machine it runs on, and the first page can be narrowed to one
  machine.
- `loopcaptain machines add <name>` names a machine by the name `ssh`
  reaches it under; `remove` and a bare `loopcaptain machines` (a list with
  when each was last heard from) go with it.
- `loopcaptain machines sync` is a process of its own beside `serve`. It
  asks each machine over the person's own `ssh` where its loops stand,
  keeps a copy in the board's state folder, and carries what the person
  sends from the board to the machine the loop runs on.
- An answer, a note, Stop, Pause and Resume work for a loop on another
  machine as for a local one. They are signed on the machine the loop runs
  on, so the loop there checks them as it checks any line.
- Start and End work for a loop on another machine: the command runs on
  that machine, never on the one the board runs on.
- The files a loop names can be opened on the board for a loop on another
  machine.
- A machine that was not heard from lately is named on the first page with
  the time it last answered; its loops stay shown as they last stood.
- Each machine needs `loopcaptain` installed and its own
  `loopcaptain watch <folder>`; it needs no board, no open port and no
  account of any service.

Out of scope: a hosted service; a board that other people log in to;
machines reached by anything but `ssh`; loops that run on a CI service;
installing `loopcaptain` on a machine for the person; starting `sync` from
`serve`.

## Capabilities

### New Capabilities

- `other-machines`: naming other machines, showing their loops on one
  board, steering and starting them there, and what crosses the network.

### Modified Capabilities

None: no capability has a spec yet.

## Impact

- New package `src/loopcaptain/machines/` (the far end, the sync, the
  copy) and a module for where the board keeps things.
- `board/discover.py` (which repositories are shown, who judges a line),
  `board/steer.py` (a copy is never started locally), `board/app.py`
  (Start and End for a copy), `board/overview.py` and the templates (the
  machine's name, the filter, the notice), `cli.py` (two commands).
- `protocol/store.py`: appending a line that already has an id.
- No change to the protocol: a loop writes what it writes today.
- `SECURITY.md`, `docs/ARCHITECTURE.md` (a new section; section 10 named
  as extended), `README.md`, `AGENTS.md` §A, the generated command page.
- New outgoing traffic: `ssh` to the machines named in the person's own
  config, started by `machines sync` only.
- No new dependency: `ssh` is the system's own.
