## Why

A Start for a loop on another machine shows "started: ... (pid N)" and
nothing more. A command that fails at once (a tool not found, a wrong
argument) leaves the page without the reason: the Run card reads the
start log of the machine the board runs on, and a copy has none.

## What Changes

- `pull` returns, for a loop whose process the machine started, the last
  lines that process printed, as that machine's own board would show them.
- The sync keeps them in `machine.json`; the Run card of a loop on another
  machine shows them where a local loop's last lines stand.
- `SECURITY.md` names these lines among what crosses the network.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `other-machines`: starting a loop on another machine also shows what its
  process printed.

## Impact

- `src/loopcaptain/machines/far_end.py` (`process_of`),
  `src/loopcaptain/board/steer.py` (`Runner.log_tail`).
- The reply of `pull` gains the optional field `printed`; `VERSION` stays 1.
