## MODIFIED Requirements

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
