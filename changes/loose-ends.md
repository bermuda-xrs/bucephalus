## Loose ends after X2 - 2026-12-22 (no harness version change)

- Run board writes retry when Windows refuses to replace a file that a reader has open.
- A PR body's Verdict section now comes from the judge's last recorded verdict, pass or fail only, so no model text is published. It read a `verdict.md` that nothing wrote.
- The hanging-hook test gives the hook 8 seconds, so a loaded machine cannot kill it before it starts.
- DEFERRED: D25 removed (the Anthropic adapter streams), D31 and D90 added to the index, D86 brought up to date.
