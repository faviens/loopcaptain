# Tasks

## 1. The far end reads

- [x] 1.1 Move `state_home` into `board/places.py` with `machines_home` beside it; verify the existing tests pass unchanged
- [x] 1.2 Add `machines/far_end.py` with the `pull` request: the watched repositories, each loop's three files, the log's tail by size and hash; verify with tests for a first pull, a tail, a rewritten log and a half-written last line
- [x] 1.3 `pull` returns each loop's untrusted ids and the process its `Runner` recorded; verify with a test that forges an inbox line
- [x] 1.4 Add the command `loopcaptain far-end` (JSON in, JSON out, an error as `{"ok": false}`); verify through `cli.main` with a malformed request
- [x] 1.5 Run `make docs-pages`, `make check` and `make specs`; all exit 0

## 2. Machines are named and copied

- [x] 2.1 Read `machines:` from the person's own config only, refuse a name that is not plain; verify with tests for a name starting with `-` and for a config beside the working folder
- [x] 2.2 Add `loopcaptain machines`, `machines add` and `machines remove [--forget]`; verify the config keeps its comments
- [x] 2.3 Add `machines/sync.py`: one turn asks a machine through a transport, checks every name of the reply and writes the copy and `machine.json`; verify with a transport that calls the far end in-process, and with replies that name `..`, an absolute path and an invalid loop id
- [x] 2.4 Add the `ssh` transport with the constant command line, a timeout and a size limit; verify the argument list in a test and the timeout with a stand-in program
- [x] 2.5 Add `loopcaptain machines sync [--once] [--every SECONDS]`; verify that one failing machine does not stop the others
- [x] 2.6 Run `make docs-pages`, `make check` and `make specs`; all exit 0

## 3. The board shows the copies

- [x] 3.1 `find_repos` includes each named machine's copies with `Repo.machine`; verify two machines with a repository of the same name get two addresses
- [x] 3.2 A copy's untrusted ids and liveness come from `machine.json`; verify a line signed on the machine counts and a forged one does not
- [x] 3.3 `Runner.start` and `Runner.kill` refuse a copy; verify no process starts whatever the route sends
- [x] 3.4 The first page and a loop's page name the machine, the first page can be narrowed to one, and a machine not heard from for 60 seconds is named with its last answer; verify through the app and by looking at the page
- [x] 3.5 Run `make check` and `make specs`; all exit 0

## 4. Steering reaches the machine

- [x] 4.1 `store.append_entry` appends a given entry once by id, signed with the local keys; verify a second call adds nothing
- [x] 4.2 The far end takes `deliver`; verify the loop there reads the line as signed
- [x] 4.3 A turn delivers the lines the machine lacks and appends the lines the copy lacks; verify an answer given while the machine is unreachable arrives once on the next turn
- [x] 4.4 A loop's page marks a line that is not delivered yet; verify through the app
- [x] 4.5 Run `make check` and `make specs`; all exit 0

## 5. Start and End on the machine

- [x] 5.1 The far end takes `start` and `end` through its own `Runner`, and refuses a command text that differs from its `loop.json`; verify with the example loop's command and with a changed one
- [x] 5.2 Start and End for a copy write a request the sync carries, and the page shows the result; verify through the app that no local process starts
- [ ] 5.3 `SECURITY.md`, `docs/ARCHITECTURE.md`, `README.md` and `AGENTS.md` §A say what is copied, what `sync` contacts and where a start runs, once reading, steering and starting are all there to describe; verify the docs tests pass
- [x] 5.4 Run `make check` and `make specs`; all exit 0

## 6. The files a loop names

- [ ] 6.1 `pull` returns the named files the machine's board would show, skipping those the request has by hash; verify a private name is never sent
- [ ] 6.2 A turn writes them into the copy through the `inside` check and removes those gone; verify the file page opens one
- [ ] 6.3 Run `make check` and `make specs`; all exit 0

## 7. Seen for real

- [ ] 7.1 Run a far end on this machine through `ssh localhost`, or a stand-in transport where no `ssh` server runs, with the example loop: see it listed with its machine, answer it, start it; note what was and was not seen in `.agent/DEFERRED_VERIFICATION.md`

## Workflow follow-up

- Archive this change in the commit that completes it: `openspec archive loops-on-other-machines`.
- Decide the open question of design.md (whether `serve` starts the sync).
