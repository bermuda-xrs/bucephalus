## Telegram, GitHub, skills and terminal: nothing is left behind after a stop - 2026-12-25 (no HARNESS_VERSION change: no prompt bytes)

- A Telegram or GitHub task that was running when its program stopped is taken up again at the next start. It counts as a
  retry: you are told, the model is told, and `limits.max_retries` holds. A task that another program still runs is left
  alone. A task without retries left ends as failed, the sender hears it, and it no longer fills the Telegram queue.
- A Telegram answer that could not be sent, or that was finished as the bot stopped, is sent at the next start. If the bot
  stops at the very moment of sending, the answer can arrive twice.
- A review comment for a GitHub task whose program stopped is kept until the task has run again, instead of being dropped.
- The merge step after the checks survives a timeout and a restart. An error is told and tried again, up to
  `limits.max_retries`, and then you are asked. `bucephalus github poll` takes up a merge step that was lost, and so does
  the next `bucephalus github run` once the checks have ended. You are not asked twice about the same push. When the push is
  more than a day old, you are asked instead of a merge by itself. A pull request
  that you merged or closed yourself is left alone, and so is one that was pushed while `github.merge` was `never`.
- A pull request whose target branch was changed is not merged by itself. You are asked, and the question names the branch. An
  approval counts only for the branch it named.
- `bucephalus skills --decay` no longer counts trials as uses of the other skills, and it calls a skill unused only when it
  was accepted more than 30 days ago.
- `bucephalus skills --add` with a skill that is already stored says so, instead of ending with an error.
- In the terminal UI, allowing or refusing a request of a delegated task continues the task that waits for it. Signing a plan
  while "send back" is open ends the sending back, and the UI no longer crashes on the next message.
