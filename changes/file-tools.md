## Reading and editing files keeps what was not edited - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- An edit no longer changes the line endings of the whole file. `write_file`, `edit_file`, `edit_lines` and `apply_patch` keep the endings the file has, also when it mixes them. A new file keeps what the model wrote.
- A file is written to a temporary file next to it and then swapped in. A character that cannot be saved, a crash or a full disk leaves the old file as it was. If the swap is not possible (another program has the file open), it is written in place. The file keeps its owner and who may read it.
- `read_file` says when a file is longer than 200,000 characters and only the start is shown, and which tools reach the rest.
- `grep` and `search` stop after 10 seconds of matching and return what they found so far. A pattern that could be slow runs in its own process, so the console keeps working.
- `apply_patch`: a hunk that only adds lines goes to the line its `@@ -5,0 +6,2 @@` header names, no longer always to the end of the file. If the header names a place that cannot be found, the patch is refused.
- `edit_file`: the message about several matches shows the count to pass.
- `edit_lines` checks a line against the text the model was shown, not only against its two-character mark, so an edit after the lines moved cannot hit another line. It needs a `read_file` of that file in the same session.
