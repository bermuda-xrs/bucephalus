## The console opens conversations with a run again - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- Since the GitHub package refactor, a conversation item lacked the `pr` field the run card reads, so opening any conversation with a run failed silently.
- Conversation items and single tasks now build `pr` in one place. A test checks that an item has every field the cards read, and another draws the real card in Node.
