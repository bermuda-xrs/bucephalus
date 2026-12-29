## The first GitHub task and the first Telegram message - 2026-12-26 (no HARNESS_VERSION change: no prompt bytes)

- `bucephalus github poll` and `bucephalus github run` refuse to start while `git_mode` is off, and say how to turn it on.
  Before, such a task ran, was paid for, changed your own checkout, and nothing was pushed. An event that arrives by
  webhook meanwhile starts no task: it is kept, you are told once, and it is handled when git mode is on. `bucephalus
  run`, the console and the terminal UI refuse a GitHub task in the same way. `git_mode` stays off by default. `config.yaml`, the README and
  `docs/GITHUB_APP.md` now explain it, and the guide says that the `gh` program is needed.
- When a GitHub task ends without a push, you get one notification that says why: no budget or steps left, stuck,
  failed, a refused push, or no file changed. A task that changed no file no longer opens an empty pull request.
- Each task from GitHub or Telegram has its own budget: `limits.channel_task_budget_usd` (default 0.50) and
  `limits.channel_task_budget_seconds` (default 600), in place of a fifth of the usual one. Nothing in a message or an
  issue can raise it, and you can change it on the Config page. A config whose `default_task_budget_usd` is 0 keeps 0 here too, until you set the new one. Tasks
  from the plain webhook and schedules keep their rule.
- In a task from GitHub, Telegram or a webhook, one answer of the model can no longer go far past the budget: its length
  is limited to the money left, but never below 4096 tokens. This holds where the price of the model is known. Your own
  tasks are not limited in this way.
- `/start` and `/help` in Telegram are answered with a short text and start no task.
- A Telegram task whose question you answer with `bucephalus approvals` or in the console goes on without a restart of
  the bot, once. If another program finished the task, its answer still arrives in the chat.
- Telegram shows the answer as text, and a failed request shows what Telegram said about it.
- A review comment that polling finds is accepted when GitHub names our repository only by its address. If GitHub does
  not name the repository of the pull request at all, the comment is still not acted on, and now you are told.
- When GitHub cannot be read because `gh` is missing or not signed in, the message says so.
