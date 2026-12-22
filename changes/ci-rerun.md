## CI reruns jobs that got no machine - 2026-12-22 (no harness version change)

- GitHub sometimes never assigns a macOS runner, which left pull requests waiting for a rerun by hand. `.github/workflows/rerun.yml` now reruns such jobs after 5, then 15, then 30 minutes, and then gives up.
- Only a job that never started, with GitHub's own "not acquired by Runner" message, is rerun. A test failure, a job cancelled by hand or a branch that has moved on is left alone.
