## Schedules and budgets keep their word - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- A budget of $0 now stays $0 everywhere: `new`, `exec`, `schedule add`, the console's tasks, schedules, presets and
  Config page. It means free models only, so a paid call is refused before it starts, with the reason. Before, $0
  became the normal budget. No budget given still means the default.
- A scheduled run whose program died is started again, within `limits.max_retries`, and you are told. Before, its
  schedule never fired again. A slow run that is still alive is left alone.
- `bucephalus supervise` gives each run its own thread, so a long run no longer makes other schedules miss their time.
- Two supervisors on one database cannot run the same task twice, and Run now cannot double a run that just fired.
- A firing, its task and its record are saved in one step, and so is an edit. A crash in between leaves nothing half done.
- In the hour that the autumn clock change repeats, schedules that run every hour now run in both passes. A fixed
  time such as 01:30 still runs once.
- A schedule without a seal no longer runs. It is paused, and you are told to remove it and add it again if it is yours.
  This also applies to schedules added before 8 November 2026.
- Editing a schedule in the console keeps the settings the page does not show: extra folders, the budget and the time
  limit. A schedule that does not match its seal cannot be edited.
- The notice at 80% of the run budget now reaches the console, `bucephalus notifications` and Telegram, once per run.
