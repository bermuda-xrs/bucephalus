## A second look at the sandbox and the test checks - 2026-12-26 (no HARNESS_VERSION change: no prompt bytes)

- A database that another program has open is safe from the agent's programs. When a program works on a copy of your
  files, its version of an SQLite database is written back only if nobody else has the database open and nothing changed
  in it meanwhile, its `-wal` and `-journal` files included. Otherwise your version stays as it is, and a note says that
  the program's version was not written. If the disk is full halfway, the version from before is put back. Close the app
  that has the database open and run the program again to keep its changes.
- The pytest check passes only when pytest itself reached its end. Tests, or code under test, that end the whole program
  early are no longer a pass, and neither is a run that was told to stop, or a failed test with a good exit code.
- The usual layout with `src` and `tests` works in the pytest check: tests can import the other folders and files of the
  task, and the `pythonpath` setting of the project is used.
- The pytest and ruff checks and a grader also work when the first entry of the task's scope is a file.
- Tool calls that a program makes from several threads each get their own answer.
- Programs and tests can open SQLite databases by an address such as `file:name?mode=memory` on Windows again. The file
  that the address stands for is still checked in every form, and in a few odd ones that were not checked before.
- Programs, commands and checks start and end faster in large folders on Windows: with 1,000 files, about 5 seconds in
  place of 11. The check of what a program changed still reads every file.
- On Linux a program can start many threads. The memory limit also counted address space that threads only set aside, so a
  program could stop with "can't start new thread" after a few.
