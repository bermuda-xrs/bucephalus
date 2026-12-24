## Command line and platforms - 2026-12-24 (no HARNESS_VERSION change: prompt text changes only where a long text is cut)

- The command line and the terminal screen print text from models, files, tools and the web as it is: square brackets are not read as formatting, and control characters are not sent to the terminal. An answer with brackets no longer makes a finished task look failed. In approvals, hidden characters are shown as codes.
- `bucephalus approvals --decide ID` needs `--yes` or `--no`. Without one of them it decides nothing and says so; before, it denied.
- In the terminal screen, "send back" ends when you open another task or when its plan changes. Opening an empty conversation leaves no task behind to sign. A key press answers only a request that is on the screen.
- An update that arrives while the terminal screen closes is dropped.
- The list of changed files keeps names with spaces whole, and a merge conflict names files in any alphabet.
- A written file that is not UTF-8 no longer breaks the evidence step.
- On a Mac in another language, start times of programs are read correctly, so child programs are found and stopped.
- A run branch that could not be made is no longer reported as open.
- Names, ids and scopes that end in a line break are refused.
- `.env` lines that start with `export` are read.
- An empty config file, section or setting means the defaults. An empty file uses the `cloud` and `review` backends of the `config.yaml` that comes with the project.
- Text that is cut says so: goals, titles, findings, notices, long Telegram messages, and what a model, a checker or a planner is shown.
