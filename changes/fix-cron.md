## One bad schedule cannot stop the others - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- A date that never comes, such as 30 February, is refused when a schedule is added or edited.
- A bad schedule already stored is paused and reported once; the others keep running, and the schedule lists still open.
- A slot hidden by a clock change is skipped instead of stopping the supervisor.
