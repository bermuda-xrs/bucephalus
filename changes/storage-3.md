## Storage: no lost anchor lines, and a console that stays quick with a long history - 2026-12-26 (no HARNESS_VERSION change: no prompt bytes)

- Two programs, or two parts of one, that write to the anchor file at the same moment no longer lose each other's lines.
  A lost line could pause a schedule as "changed", or report a normal deletion as tampering. The programs now take turns,
  with a small `chain.anchor.lock` file next to the anchor. The turn ends by itself when a program is stopped or crashes.
  Older versions do not know about the turns, so do not run an old and a new version on the same data at once.
- A line that was cut off by a power cut or a full disk no longer swallows the line after it.
- The run list, a conversation and the budget checks find the cost of a run at once, however many tasks there are. An
  existing database gets the new index when it is first opened; version 30 can still open it.
- While a task runs, the check of the records asks the database a few questions in all instead of three for each task, and
  reads the anchor file a few times instead of once for each deleted task. It finds the same changes as before.
- `glob`, `grep` and the console's folder view decide much faster whether a file is protected. The rule is the same.
- Checking or restoring a backup no longer needs memory for the whole database.
- A task starts without a search through the whole history when no skill is in use.
