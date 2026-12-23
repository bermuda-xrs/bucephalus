## A resumed task does its actions again, and every retry is visible - 2026-12-23 (no HARNESS_VERSION change: only a retry adds text)

- Step numbers start at 0 on every run, so the same action at the same step returned the earlier run's result and did nothing. Receipts now belong to one run.
- A run that died before it ended still never repeats an action. An approved action has a receipt of its own, tied to the approval.
- The harness tells the user at every retry: in the console, the terminal UI, the CLI, `bucephalus notifications` and Telegram when it is on. It also says when retries run out. This covers a failed task started again, a dropped model call and a board item the judge sent back.
- The model is told too: what failed, which retry this is, and which actions already succeeded.
- New setting `limits.max_retries`, default 3, 0 for never. It is on the Config page. Retries share the task's budget and wait 2, 4, then 8 seconds between model calls.
- The Anthropic library (2 retries) and the Claude CLI (up to 10) retried by themselves, unseen. The library's retries are off, and the CLI is stopped at its first retry, so both follow the setting.
