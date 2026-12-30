# Tasks

## 1. The folder and the rules

- [x] 1.1 Commit `openspec/config.yaml`, `openspec/specs/` and `openspec/changes/archive/`; verify `openspec list` runs in a fresh checkout
- [x] 1.2 Add `make specs` (`openspec validate --all --strict`, telemetry off); verify it exits 0 here and 1 on a change whose spec has a requirement without a scenario
- [x] 1.3 Add the CI job `specs` to `.github/workflows/ci.yml` with OpenSpec pinned; verify the workflow file parses (`actionlint` or the pre-commit hook)
- [x] 1.4 Write the steps into `AGENTS.md`: "How a change moves", "Where each fact lives", "Checks"; verify `tests/test_neutral.py` and the docs tests pass
- [x] 1.5 Run `make check` and `make specs`; both exit 0

## Workflow follow-up

- Archive this change in the commit that completes it: `openspec archive adopt-openspec`.
