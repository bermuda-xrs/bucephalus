## GitHub: nothing lost, nothing started twice, only our own pull request - 2026-12-24 (no HARNESS_VERSION change: no prompt bytes)

- Only a pull request from our own repository is updated, offered for merge or merged. The address stored for the task is
  used first, and the branch name only after that. Every `gh` call of a push names the repository of the remote.
- The checks on `.github` look at the old and the new place of a moved file, at the push and at the merge.
- An approved push stays approved until it worked. You are told of every retry, up to `limits.max_retries`, then you are asked again. When a run
  stopped in the middle, so nobody knows whether the push happened, you are asked again. An approved merge is kept while
  GitHub cannot be read. An automatic push that fails becomes a question instead of being lost.
- `bucephalus github poll` keeps running after an error. A repository that cannot be read waits by itself, with growing
  waits, and the others go on. You are told once, in the console, in `bucephalus notifications` and on Telegram.
- Every page of events and of checks is read. Checks that were not all read never count as passed.
- The first poll of a repository starts from now. After an update, polling goes on from the last event the older version
  recorded.
- An event that arrives both by polling and by webhook is handled once. It counts as handled only after it worked; a
  webhook that could not be handled is answered with an error, so it can be delivered again.
- A task from GitHub can run only after its folder, its file and its event exist.
- A failed check on the commit we pushed opens a repair round also when GitHub names our own account as the sender.
- While GitHub answers "unknown" about a merge, it is asked again for up to a minute.
