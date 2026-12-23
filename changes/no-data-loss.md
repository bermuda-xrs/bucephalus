## Backups, keys and memory no longer lose data - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- A backup made while a task starts, a conversation is deleted or memory is written can be restored. Each new backup is checked, and made once more if its parts disagree. If it still fails, it is kept and the console says why.
- Two backups in the same second get different names. A backup that fails halfway leaves no file in the list.
- Saving or removing a key stops with a clear message when the key file cannot be read or is damaged, and leaves the file as it is. Before, the other keys were lost. Two programs saving keys at once keep both.
- Memory that was changed outside Bucephalus is no longer accepted by the next memory write, by tidying, or by `memory --forget` with a word that matches nothing. The write is refused until a person runs `bucephalus memory --accept` or accepts it on the Memory page.
- Forgetting a line no longer accepts the other lines of memory that was changed outside. The CLI and the console say that the rest still waits, and show any text there that is not a memory line.
- `memory --consolidate` records the tidied memory, so it is no longer refused afterwards.
- Two programs writing memory at once keep both entries.
