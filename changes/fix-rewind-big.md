## Rewind never deletes files too big for a checkpoint - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- Files over 10 MB are not in checkpoints, and a rewind deleted them from the task's scope with no way back. They now stay as they are, and the CLI and console name them.
- A small file that has since grown over the limit is also left alone. If a folder holding a big file would have to become a file, the rewind is refused.
