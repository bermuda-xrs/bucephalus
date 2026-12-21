## Changelog and DEFERRED fragments - 2026-12-22 (no HARNESS_VERSION change: no prompt bytes)

- A PR's changelog entry is now its own file, `changes/<slug>.md`, and a new DEFERRED item is
  `changes/deferred/D<n>.md` (its index row, then its section). Two PRs no longer both edit the top of
  `CHANGELOG.md` or the end of the DEFERRED index, so merging one no longer leaves the other conflicting.
- `scripts/fold_fragments.py` folds the fragments into `CHANGELOG.md` and `docs/DEFERRED.md` at a wave close and
  deletes them; newest entry on top, as before. `--check` only validates. Both files keep their content and layout.
- `tests/test_doc_fragments.py` fails on a malformed fragment, a D-item number already in DEFERRED, and an index row
  with no section. The HANDOVER anchor test also finds a D-item that is still a fragment.
- HANDOVER, KICKSTART and `changes/README.md` say how to add an entry.
