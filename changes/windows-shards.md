## Windows CI runs in four parts - 2026-12-22 (no harness version change)

- The Windows suite took 19-24 minutes against 2-4 on the other systems. It now runs as four parallel jobs with `pytest --shard K/N`, which puts every test in exactly one part.
- `test (windows-latest)` is now a job that passes only when all four parts pass, so the ruleset on `main` is unchanged.
