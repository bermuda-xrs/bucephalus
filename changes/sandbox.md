## The sandbox: tests run behind the fences, and nothing is lost on the way back - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- The project's own tests, run by the `pytest` check or by a `verify.py` in the task's folder, can no longer read files
  outside that folder or start programs. `sandbox.tests_may_start_programs: true` in the config file allows programs for
  one project, and the refusal names it. Reading and starting programs are now off unless a caller asks for them by name.
  A grader in `grader_dir` is the user's own and keeps both, but cannot reach the agent's own database and records.
- On a PC without symlinks, deleting or renaming a file in code now also happens in the real folder. A file that changed
  outside meanwhile, was left out of the copy, or was moved to a place nothing is kept in stays, and the run says so.
  A program that was stopped deletes nothing.
- A program may start with `from __future__`, and error messages give its own line numbers. The guard has its own namespace.
- A task folder that does not exist yet is created before the program runs, so its output is kept.
- Links inside a task's folder are left out of the copy and named. Deleting, renaming and writing check the real path.
- Folders that lie inside each other work. Before, on a PC with symlinks, this failed or could empty the inner files.
- A file that is locked during the copy back is reported and the rest is copied.
- A program that prints one endless line can no longer fill the memory, and one tool call is at most 64 million characters.
- Writing A, then B, then A in one program leaves A.
- Protected files in a task's own folder are no longer in the copy a program works on. The program's own file is no longer
  copied into the project when the task's folder is the project itself.
- Opening an already open file by its number, and writing to the null device, work in the sandbox.
- Isolated checks: a pull request's program can no longer make its failing check count as "not run". A start that fails or
  hangs is "could not start", not a failed check. GitHub polling goes on while isolated checks run, and a comment that
  arrives meanwhile starts a new round. More secret-looking files, and files behind a folder link, stay out.
- `json_schema` and `expected_value` check the common schema words. A task with a word they do not know is refused when it
  is created, and an older one fails with the word named. A slow `pattern` is stopped.
- The lint note after a write uses the same settings as the `ruff` check, never those in the task's own folder.
