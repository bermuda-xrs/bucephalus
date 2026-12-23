## Memory: your own text stays, and search and tasks see what is really there - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- Text in a memory file that is not a memory line, such as a heading or a note you typed and accepted, is no longer
  lost when the agent writes memory, when memory is tidied, or when a line is forgotten. It stays where it was.
- That text counts toward the file's limit. The oldest memory lines make room, as before. When your text alone leaves
  too little room, nothing is changed and the message says what to shorten. `bucephalus memory --consolidate` now lists
  each line it dropped.
- Forgetting, accepting and tidying memory, in the console and on the command line, now update the search index at once.
  Lines nobody has accepted yet are indexed as untrusted.
- A task that starts while memory is being written waits up to two seconds for it. If memory stays busy, the task runs
  without it and its log says so (event `memory.busy`); before, the log said memory had been tampered with. The
  integrity check waits the same way before it raises an alarm. A task gets exactly the text that was checked.
