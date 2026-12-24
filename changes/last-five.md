## Five small problems left from the review - 2026-12-24 (prompt text changes; HARNESS_VERSION 31 comes with the end of the round)

- `bucephalus exec --output-format stream-json` escapes characters that can steer a terminal. The JSON holds the same text.
- `bucephalus tune` on a config without a model says what to set, and an empty section no longer stops it.
- An approval without a preview reaches the editor instead of ending the task with an error.
- When a long line of evidence is cut to fit the context, the cut is marked and the line keeps its ticket number.
- Tests: a run that loses a worker now ends and names the test. Before, it could hang without a word.
