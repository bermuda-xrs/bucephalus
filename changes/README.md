# Changelog and DEFERRED fragments

A PR adds its changelog entry and any new DEFERRED item as files here, so parallel PRs do not
conflict at the top of `CHANGELOG.md` and `docs/DEFERRED.md`. The wave close runs
`python scripts/fold_fragments.py`, which folds every fragment into those two files and deletes it.
`python scripts/fold_fragments.py --check` only validates; `tests/test_doc_fragments.py` runs the same check.

A changelog entry is `changes/<slug>.md`, one entry per file:

```markdown
## G-Z one short title - 2026-12-22 (no HARNESS_VERSION change: no prompt bytes)

- What changed, in the same bullets a CHANGELOG entry has.
```

A new DEFERRED item is `changes/deferred/D<n>.md`. Take the next number not in `docs/DEFERRED.md`
and not taken by another open PR. The first line is its index row, then its section:

```markdown
| D105 | open: one line of state |

## D105 - title (2026-12-22, G-Z)

What is open, and what closes it.
```

Closing or changing an existing item still edits `docs/DEFERRED.md` directly.
