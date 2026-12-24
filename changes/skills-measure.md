## Skills and measurement count what they should - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- A task marked "never break this task" now stops the promotion of a skill that breaks it, in `bench/run.py paired`, `skills --gate` and the console. The mark was stored but never used.
- One skill version gets one fixed set of trials. Its first `paired` run fixes the tasks, a pair with a result is never run again, and there is no verdict before every pair has a result. Pairs that never got one (a crash, a plan limit, no budget to start) are completed by the same command. A new version starts fresh. Where an older database holds repeated results, the first one counts.
- Paired trials use the budget that the suite gives a task.
- A skill needs 5 uses in the last 30 days before a poor success rate can demote it. A skill without any use is still demoted as unused.
- A skill file with Windows line endings can be loaded after it is stored, and its front matter is read.
- A damaged skill is left out of a task, the user is told how to repair it, and the task goes on. It also no longer stops the decay pass.
- With the judge on, the check pass rate counts one result per attempt; it could show 200%.
- A benchmark reset stays inside its own folder: links in it are removed and what they point to is kept, and a path that goes through a link is refused.
- Two skills stored at the same moment get two versions, and neither replaces the other.
- A suite import is saved whole or not at all.
