# Proposal

## Why

A change to what the board does is agreed in an issue and then lives in
commit messages. The repository holds no place that says, requirement by
requirement, what the board must do, and no place for a change that is
still being built: its design sits in an issue, its open steps nowhere.
A second writer cannot see what is agreed and what is left.

## What Changes

- The repository carries an `openspec/` folder: `openspec/specs/` holds
  what the board and the command line must do, `openspec/changes/<name>/`
  holds one change in flight (proposal, requirements, design, tasks).
- `AGENTS.md` says when a change needs one: every `feat`, and every `fix`
  that changes a requirement. A `docs`, `test`, `ci`, `chore` or `refactor`
  commit, and a `fix` that restores what a spec already says, needs none.
- `make specs` checks every change and spec
  (`openspec validate --all --strict`), and CI runs it in a job of its own.
- A change is archived in the commit that completes it, which moves its
  requirements into `openspec/specs/`.

Out of scope: writing specs for what the board does today. A capability
gets its spec when a change first touches it.

## Capabilities

### New Capabilities

None: this change adds no behaviour of the board (`skip_specs: true`).

### Modified Capabilities

None.

## Impact

- New: `openspec/config.yaml`, `openspec/specs/`, `openspec/changes/`.
- `AGENTS.md`: "How a change moves", "Where each fact lives", "Checks".
- `Makefile`: target `specs`. `.github/workflows/ci.yml`: job `specs`.
- A contributor who changes behaviour needs the `openspec` command line
  (Node.js 20 or later). `make check` does not need it.
- No file for one agent product is committed: OpenSpec is set up with
  `--tools none`, and a contributor adds their own agent's files locally.
