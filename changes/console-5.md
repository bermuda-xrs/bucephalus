## The first call on the Anthropic API: a saved key works, and a problem is told - 2026-12-26 (no HARNESS_VERSION change: no prompt bytes)

- The Keys page offers `ANTHROPIC_API_KEY`, also with a config from before this version, and the key saved there is
  used. The order is: the environment variable or `.env`, then an Anthropic sign-in on this computer, then the saved
  key. If you give a backend its own `api_key_env`, the key of that name comes first. A key that you save or remove
  counts from the next call on, without a restart.
- When a model refuses or cannot be reached, the console says why and what to do: a missing key, a wrong key and where
  it came from, no credit, no connection. Before, it said only "Internal error". The reason also stays on the task, for
  a plan that could not be drafted and for a run that failed. Keys and the private parts of addresses are taken out of
  it, and other internal errors are still not shown.
- A lost connection while the newest model of a tier is looked up is tried again, like one during a call.
- A running task with many calls no longer freezes the page: it is drawn at most once per frame.
- Rewind and Changes say which steps had no saved copy of the files, and why, in place of "it changed nothing". The
  Verbose view shows it at the step.
- On Linux, a task or program that ended at the very moment it was looked at could be reported as still running. Now it is not.
