# other-machines Specification

## Purpose

One board for the loops a person runs on several machines: which machines
are asked, what is shown of their loops, how the person's answers and
starts reach the machine a loop runs on, and what crosses the network.

## Requirements

### Requirement: Naming a machine
The command line SHALL let the person add and remove a machine by the name
`ssh` reaches it under, and SHALL keep the names in the person's own config
only. A name that is not a plain host name, optionally with a user, SHALL
be refused.

#### Scenario: A machine is added
- **WHEN** the person runs `loopcaptain machines add build-box`
- **THEN** the person's own config lists `build-box` under `machines`
- **AND** the command says which file it wrote

#### Scenario: A name that would be read as an option is refused
- **WHEN** the person runs `loopcaptain machines add -oProxyCommand=x`
- **THEN** nothing is written and the command exits with an error

#### Scenario: A config that comes with a checkout names a machine
- **WHEN** a `loopcaptain.local.yaml` beside the working folder lists a machine
- **THEN** that machine is neither asked nor shown

### Requirement: Loops of every named machine on one board
While `loopcaptain machines sync` runs, the board SHALL show each loop of
each named machine beside the local ones, with the same pages, and SHALL
say for every such loop which machine it runs on.

#### Scenario: A loop on another machine appears
- **WHEN** a named machine watches a repository with a loop and a sync has run
- **THEN** the first page lists that loop with the machine's name
- **AND** its page shows its rounds, findings and questions as the machine's own board would

#### Scenario: The first page is narrowed to one machine
- **WHEN** the person picks a machine on the first page
- **THEN** only the loops of that machine are listed

#### Scenario: Two machines hold a repository of the same name
- **WHEN** two machines each watch a repository called `tools`
- **THEN** each has an address of its own on the board and neither hides the other

### Requirement: A machine that does not answer
The board SHALL keep showing the loops of a machine as they last stood, and
SHALL name on the first page every machine that was not heard from lately,
with the time it last answered and the reason where one is known.

#### Scenario: A machine is switched off
- **WHEN** a named machine stops answering
- **THEN** its loops stay listed
- **AND** the first page names the machine and when it last answered

#### Scenario: Sync is not running
- **WHEN** machines are named and no sync has run lately
- **THEN** the first page says so and names the command that starts it

### Requirement: Steering a loop on another machine
An answer, a note, a finding's settlement, Stop, Pause and Resume sent from
the board to a loop on another machine SHALL reach that loop's inbox on its
own machine, once, signed there with that machine's key for the loop.

#### Scenario: An answer reaches the loop
- **WHEN** the person answers a question of a loop on another machine and a sync has run
- **THEN** the loop's inbox on its machine holds the answer once
- **AND** the loop reads it as signed

#### Scenario: The machine is unreachable when the person answers
- **WHEN** the person answers and the machine cannot be reached
- **THEN** the board shows the answer as sent and not yet delivered
- **AND** it is delivered when the machine answers again

#### Scenario: A line the machine's own board did not write
- **WHEN** the inbox on the machine holds a line its board did not sign
- **THEN** the board shows that line as not from the board and it answers no question

### Requirement: Starting and ending a loop on another machine
Start for a loop on another machine SHALL run the loop's declared start
command on that machine, under that machine's rules for a start, and End
SHALL signal the process there. The machine the board runs on SHALL never
run the start command of a loop that lives on another machine. The board
SHALL show the last lines the started process printed, as the board of
that machine would.

#### Scenario: Start runs on the loop's machine
- **WHEN** the person ticks the command and presses Start for a loop on another machine
- **THEN** the command runs on that machine in the loop's repository
- **AND** the loop reads as running on the board after the next sync

#### Scenario: The command changed on the machine
- **WHEN** the loop's start command on its machine differs from the one the person saw
- **THEN** nothing is started and the board says the command changed

#### Scenario: A copy is never started locally
- **WHEN** any route asks the board to start a loop that lives on another machine
- **THEN** no process is started on the machine the board runs on

#### Scenario: The started command fails at once
- **WHEN** a command started on another machine prints why it failed and ends
- **THEN** the loop's page shows those lines after the next sync

### Requirement: What crosses the network
Only `loopcaptain machines sync` SHALL contact another machine, only the
machines named in the person's own config, and only by running the system's
`ssh` without a prompt. Nothing a loop wrote and nothing a browser sent
SHALL become part of a command line.

#### Scenario: The board alone runs
- **WHEN** `loopcaptain serve` runs and `machines sync` does not
- **THEN** no connection to another machine is made

#### Scenario: A loop's text holds shell characters
- **WHEN** a loop's id, title or answer holds quotes, spaces or a semicolon
- **THEN** the command line run for that machine is the same as for any other loop

#### Scenario: ssh would ask for a password
- **WHEN** a machine can only be reached with a typed password
- **THEN** the sync does not wait for one and reports the machine as not reachable

### Requirement: What a machine hands out
A machine SHALL hand out only the loops of the repositories it watches
itself, and of their other files only those a loop names and the board
would show locally. What it sends SHALL be treated as untrusted on arrival:
no name from it places a file outside that machine's folder of copies.

#### Scenario: A repository the machine does not watch
- **WHEN** the sync asks a machine for a repository that machine does not watch
- **THEN** the machine refuses and nothing is read or written there

#### Scenario: A reply names a path outside the copy
- **WHEN** a machine's reply names a repository, loop or file with `..` or an absolute path
- **THEN** that entry is left out and nothing is written outside the machine's folder of copies

#### Scenario: A key file is named by a loop
- **WHEN** a loop on another machine names a file the board would not show locally
- **THEN** the machine does not send it
