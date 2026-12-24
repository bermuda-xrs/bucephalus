## Commands and MCP servers: no hang, no lost replies, and commands that work as written - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- MCP servers: the time limit now also covers sending. A server that sends more than 128 million characters, or 1000
  requests of its own, without answering is stopped. The programs a server started end with it, also when it ends by itself.
- MCP replies: one reply may be up to 32 million characters (before: 1 million, and a longer one stopped the server). The
  model gets the first 20,000 and is told how many were left out. A picture is named with its size. A longer reply is
  dropped, the call says so, and the server goes on.
- An MCP tool with a description that cannot be used is switched off alone, and one message names it on the console, in
  the notifications and on Telegram. Before, some of these ended the task. Text from a server is cleaned of control characters.
- `run_command`: paths with backslashes work on Windows, and a script can import the file beside it.
- `run_command`: `ruff check` and `ruff format` work, also as `python -m ruff`. They run on a copy of the task's folders,
  with the same settings as the `ruff` check. Options that name other files (`--config`, `--output-file`, `--cache-dir`)
  and paths outside the task's folders are refused.
- `ruff` and `node` are never taken from a folder the task may write to, in a command, in the note after a write and in the
  `ruff` check. A `ruff` or `node` that is a batch file is not used with file names or options from the model.
- Code in the sandbox can no longer change the mode, dates or owner of a file outside the task's folders, also not through
  a link, an open file or an open folder. Deleting, renaming and making files relative to an open folder check the real place.
- An empty folder that code makes is kept.
- A file that is locked or cannot be read is left out of the copy a program works on, and the run says so. The `pytest` and
  `verify.py` checks do not pass while such a file is missing.
- A task whose scope is one file works on a copy of that file on every system, so replacing or deleting it changes the real file.
