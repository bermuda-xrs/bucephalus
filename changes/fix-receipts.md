## A resumed task does its actions again - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- Step numbers start at 0 on every run, so the same action at the same step returned the earlier run's result and did nothing. Receipts now belong to one run.
- A run that died before it ended still never repeats an action. An approved action has a receipt of its own, tied to the approval.
