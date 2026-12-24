## The sandbox reads a name the way the system does - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- A path with a step up (`..`) after a linked folder is checked at the place it really leads to, on Linux and macOS.
- A database is checked by its file, whatever the rest of its address says, and is named by a path only.
- Checks in one thread no longer pause the checks of the others.
- Opening a file to read with a flag that empties or deletes it counts as a write.
- On Windows, files opened through the system's own calls follow the same rules, the registry cannot be changed, and pipes
  of other programs are refused.
- The fence stops mistakes and simple tricks. For code you do not trust, use an isolated run: a program in the same process
  as its guard can still find ways around it.
- Telegram: a task that started the very moment it was saved could finish without its answer being sent. The task and its
  chat are now saved in one step.
