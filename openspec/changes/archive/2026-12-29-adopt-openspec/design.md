# Design

## Context

See proposal.md, Why. `AGENTS.md` owns how a change moves, the ledgers in
`.agent/` own open observations, `docs/ARCHITECTURE.md` owns decisions and
`standard/LOOPS.md` owns the protocol. OpenSpec must take a place among
them without a second copy of any fact.

## Goals / Non-Goals

**Goals:**

- One place for what the board must do, and one for a change in flight.
- A check that fails on a malformed change, run by CI.

**Non-Goals:**

- Specs for today's behaviour written in one go.
- A workflow that needs one agent product.

## Decisions

1. **`openspec/` at the repository root, schema `spec-driven`.** It is
   what `openspec init` writes and what every OpenSpec command expects.
   Rejected: a folder under `docs/`, which the site would publish and the
   command line would not find.
2. **Set up with `--tools none`.** Rule 8 of `AGENTS.md` lets nothing need
   an agent product. `AGENTS.md` describes the steps in words, so any agent
   and any person can follow them with the command line alone. Rejected:
   committing the skills and commands of one or of every agent, which is
   dozens of generated files that go stale with each OpenSpec release.
3. **`make specs` is its own target and its own CI job, outside
   `make check`.** `make check` needs Python and `uv` only; putting
   OpenSpec into it would make every contributor install Node.js to run
   the tests. CI runs the released package at a pinned version through
   `npx`, with its telemetry off.
4. **Each fact keeps one owner.** A change's `design.md` holds decisions
   while the change is built; at archive, each decision that outlives the
   change becomes a section of `docs/ARCHITECTURE.md`. A spec never
   restates the protocol: it points to `standard/LOOPS.md`. The ledgers
   stay as they are: a finding that is picked becomes an OpenSpec change.
5. **Only behaviour needs a change folder.** `feat`, and a `fix` that
   changes a requirement. Asking it of every commit would bury the specs
   in changes that say nothing.

## Risks / Trade-offs

- [The specs cover only what changes touched] → said in `AGENTS.md`; a
  capability gets its spec with the first change to it.
- [A new OpenSpec release changes the validation] → CI pins the version;
  raising it is a commit of its own.
