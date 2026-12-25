## The sandbox: names, tool calls, characters and time - 2026-12-25 (no HARNESS_VERSION change: only a refusal message adds text)

- A protected file stays protected however its name is spelled: in capitals, with a dot or space behind it, or by its short
  Windows name. Code that the agent runs is now refused the same names as its file tools, at any depth in the task's
  folders: `.env`, `config.yaml`, `policy.md`, `anchor` and `skills_store`.
- Text in a file that a program prints can no longer be taken for a tool call.
- With writes allowed without asking, only a text that stands whole in the program itself reaches your memory or a tool that sends
  something out. A text, number or name that the program got elsewhere is refused there, and the agent is told to make the
  call outside the program. So is a sentence that the program fills in with a value. Files that a program opened by itself now count as read by the agent: copying their text into
  another file through a tool, or into code, is refused inside a program where it would need your approval outside it.
- Programs and tests run in UTF-8, so printing Greek, Korean or a check mark no longer fails on Windows. Files that a
  program opens without naming an encoding are now read as UTF-8 too; the packaged app is now built to do the same.
- `asyncio` works in programs, commands and the pytest check. The network stays closed: a loop
  gets one pair of sockets that are joined only to each other, and on Windows two ways to the network that the sandbox did
  not see are closed.
- A program can no longer end or signal your other programs, unless it may start programs.
- On Windows, a file that gets a new name in other capitals keeps the change, and gets the new name.
- A program that leaves another one running no longer holds the run past its time limit.
- On Linux and macOS, a program ends by itself when Bucephalus is killed: at once on Linux, and at most about 15 seconds
  after its time limit on macOS.
- A program that starts another one through a tool gets only the time that is left.
- An isolated system that could not be removed is tried again, by the next run too, and the log names it and how to remove it.
- Code with Windows line ends runs unchanged. `Path.home()`, `getpass.getuser()` and copying a file that may be read work.
- On macOS, a file that the agent changes keeps its access list and attributes.
- A tool call right after a line that was printed without its end no longer waits until the time is up.
