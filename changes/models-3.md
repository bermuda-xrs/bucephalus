## Models and core: cut tool calls, clock changes, honest checks and clear errors - 2026-12-25 (no HARNESS_VERSION change: no fixed prompt text; the model gets a new note only after a call that did not arrive whole)

- **A tool call that did not arrive whole is never run.** When an answer reaches the output limit inside a tool call, or its arguments are damaged, nothing is written or run. The model is told, and asked for a smaller call. A model whose every call is cut is stopped as stuck.
- **With Ollama's own tool mode, a sentence before a tool call no longer ends the task.** The call is run.
- **A schedule in the hour that the clock skips in spring runs that day**, at the same distance from midnight: 02:30 runs when the clock shows 03:30. Several times in that hour each run once.
- **A paid server that reports no usage is charged an estimate** of what was sent and received, so the budget holds. The call is marked as estimated. Free and local servers still cost nothing.
- **The pytest check needs at least one test that passed.** When every test was skipped or expected to fail, it says so and gives the reasons.
- **The pytest and ruff checks look at every folder of the task**, not only the first. A single file in the task's scope is named as not checked.
- **The monitor says how many events it did not read.** A long task no longer comes back as plainly clean when its start was left out.
- **A damaged config file gives a short message** with the file and the line, and never a value from the file. A setting of the wrong kind is named.
- **A `.env` file that begins with a byte order mark is read whole**, UTF-16 files from Windows tools included.
- **A lock that could not be taken is let go**, and a released lock is not shown as held when another program is reading its status.
- **An exact id of an older Claude model is sent only what it takes**: no adaptive thinking for the 4.5 models, and no effort for Haiku 4.5 and Sonnet 4.5. An effort that the model does not have is named before the call.
