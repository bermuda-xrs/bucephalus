## Checkers no longer say yes too easily - 2026-12-23 (no HARNESS_VERSION change: no prompt bytes)

- The judge sees files that are new to git, not only changed ones. A new file is shown up to 3,000 characters and all of them up to about 6,000; past that, and for binary files, it is told what was left out. A new or changed file that is protected, has a secret's name or lies behind a link is named, not shown. Files that git ignores are named, and a cut diff says so. The git index is not touched.
- The judge reads the diff through the project's own git helper, so programs named in the repository's git settings do not run and its attribute files do not change what the judge sees. If git cannot give a diff, the judge is told so instead of reading "none".
- A judge verdict that is one code block and nothing else is read. Any other text beside it is still a fail.
- The monitor reports `unknown` when it cannot read a reply, or a line of one. That covers an empty reply, a refusal and other formatting. It is saved with the findings, and `bucephalus monitor` and `bucephalus alerts` show it. Before, it counted as clean.
- Number checks refuse values that are not finite.
- `true` and `1`, and `false` and `0`, are different values in `expected_value` and in an `enum`. `1` and `1.0` are still equal.
- The `ruff` check ignores settings and ignore files inside the folders the task may write. The project's own Ruff settings above those folders still count. If Ruff skips every file, that is not a pass.
- An output schema may give a list of types, such as `["string", "null"]`, at any depth. Before, the check raised an error and the task could not pass. `"null"` on its own is checked too.
