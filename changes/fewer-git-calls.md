## Fewer git processes per commit - 2026-12-22 (no harness version change)

- `git_dirs` asks git for both directories in one call, and a commit reads them once instead of twice. A commit starts 3 fewer processes, about 0.3 s on Windows. The checks on the worktree's identity and on `.git` are the same.
