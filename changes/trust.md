## Trust: text from outside no longer passes as yours - 2026-12-23 (no HARNESS_VERSION change: only a child's goal adds text)

- A long passage of untrusted text (12 words in a row) is now recognised inside a larger argument, also when it was
  re-wrapped, re-cased, shortened or stored as JSON. Short shared phrases stay yours. So do your goal and the messages
  you send, even when a page quotes them. A file that was read can still be changed and written back to the same path.
- A file that was read can now be edited by quoting it: `edit_file` was refused every time. Copying text that was read into
  another file in scope, or into code, asks a person, who sees all of it with the place first; more than 20,000 characters is refused, and
  Telegram offers no approve button for what it cannot show. The automatic reviewer never
  decides this. Memory, outward tools and a path that came from outside stay refused.
- Text a program reads through `call_tool`, the output of hooks, the evaluator's notes and a shortened tool result are
  recorded as untrusted, like a direct tool result. A child task's answer carries the lowest trust the child saw.
- A path becomes known only through a call that worked and named it before any untrusted text did, or because the task's
  own listing, search or program run named a file that exists in its scope. Known paths are kept with the tool receipt,
  so they survive a restart.
- A tool that changes something and is called without arguments is now reviewed. `git_push` and `pr_push`, which are
  made to be called that way, behave as before; so do tools that only read.
- A child task now has its parent's grading folder protected, and its tool limits are stored with it
  (event `tools.restricted`), so a restart keeps them.
- The file patterns of `search` are held to the same rule as those of `glob` and `grep`.
- When a full context is handed to a child, the child is told the ids of the material and the parent keeps references to
  it. If the child has to wait, the parent waits too (event `delegation.paused`) and goes on with the same child later.
  That child's answer format now names its required key; without it no answer could pass the check.
