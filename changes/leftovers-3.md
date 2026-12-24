## Local-only runs, schedules, GitHub comments and slow sites: leftovers of phase 3 - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- With `profile: local`, a model that Ollama passes on to the cloud is refused. A cloud tag such as `:cloud` or `-cloud` is
  refused when the config is read. Before every call the server is also asked where the model runs, so a renamed one is
  found too. With `profile: mixed` nothing changes.
- Correcting a scheduled run no longer blocks its schedule. The correction counts as the run.
- A benchmark task without a budget gets the default budget. A budget of 0 still means free models only.
- When Ollama answers that it is busy (429 or a 5xx code), the call is tried again up to `limits.max_retries`, and you are
  told at every retry.
- A scheduled run goes on when you answer the question of its child task. A GitHub task goes on by itself when you answer
  its own question or that of its child.
- Error texts, notices, the Models page, the config page and the harness card show the address of a model server without the
  user name, the password and the query. A config that is refused is explained by the names of the settings, without their
  values.
- A review comment or a failed check that arrives while the task runs, or while it waits for your answer, is kept for the
  next repair round. It counts toward the limit of kept events per person.
- Fetching a page has a limit of 60 seconds for robots.txt, redirects and the page together. A web search has the same limit.
  The model is told when a site was too slow.
- The Telegram bot answers a picture, voice message, file or other kind that it cannot read. A caption is the task, and the
  answer says that the rest was not read.
- The redirects of a web search get the same address check as those of a page.
- You are told when an MCP server does not start.
- A list argument of an MCP tool says what is in the list. A list without a usable description may hold anything.
