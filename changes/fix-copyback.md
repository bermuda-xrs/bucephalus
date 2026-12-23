## Files saved while code runs are kept - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- Where the sandbox works on a copy (Windows without symlink rights), files changed outside during a run went back to their old text. Only files the program changed are copied back now.
- If both sides changed a file, the outside version stays and the result says so.
