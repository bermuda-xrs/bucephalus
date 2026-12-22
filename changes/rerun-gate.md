## CI reruns a Windows part that got no machine - 2026-12-23 (no harness version change)

- The automatic rerun skipped a Windows part that never got a machine, because the check that sums up the four parts then really fails. That check's own failure no longer counts; a part that really failed still stops the rerun.
