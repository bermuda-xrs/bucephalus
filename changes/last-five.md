## Saved changes are seen at once, cached tokens have a price, and what was left from the review - 2026-12-24 (prompt text changes; HARNESS_VERSION 31 comes with the end of the round)

- `bucephalus exec --output-format stream-json` escapes characters that can steer a terminal. The JSON holds the same text.
- `bucephalus tune` on a config without a model says what to set, and an empty section no longer stops it.
- An approval without a preview reaches the editor instead of ending the task with an error.
- When a long line of evidence is cut to fit the context, the cut is marked and the line keeps its ticket number.
- Tests: a run that loses a worker now ends and names the test. Before, it could hang without a word.
- Each thread has its own database connection. While one thread was reading, another could miss what it had just saved, so
  a new task could be "not found" for a moment.
- Cached tokens count at the input price unless the config gives `cache_read_per_mtok`. They counted as free when only the
  input and output price were set, so a run could pass its budget.
- The console says why a task failed, and the foot of its sidebar is no longer cut off.
- The time that the computer sleeps no longer counts against a task's time budget. Closing the laptop during a task could
  end it as out of budget.
