from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("fold_fragments", ROOT / "scripts" / "fold_fragments.py")
ff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ff)

CHANGELOG = "# Changelog\n\nIntro.\n\n## Old entry - 2026-12-01\n\n- old\n"
DEFERRED = ("# Deferred: open issues only\n\nIntro.\n\n| entry | state |\n|---|---|\n| D2 | open: two |\n"
            "| D7 | known: seven |\n\n---\n\n## D7 - seven (2026-12-01)\n\nSeven.\n\n## D2 — two\n\nTwo.\n")


@pytest.fixture
def root(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "changes" / "deferred").mkdir(parents=True)
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    (tmp_path / "docs" / "DEFERRED.md").write_text(DEFERRED, encoding="utf-8")
    (tmp_path / "changes" / "README.md").write_text("# How to add an entry\n", encoding="utf-8")
    return tmp_path


def _put(root, rel, text):
    (root / rel).write_text(text, encoding="utf-8")


def test_the_fragments_in_this_checkout_are_well_formed():
    assert ff.problems(ROOT) == []


def test_a_well_formed_set_has_no_problems(root):
    _put(root, "changes/a.md", "## A thing - 2026-12-22 (no HARNESS_VERSION change)\n\n- did a\n")
    _put(root, "changes/deferred/D8.md", "| D8 | open: eight |\n\n## D8 - eight (2026-12-22)\n\nEight.\n")
    assert ff.problems(root) == []


@pytest.mark.parametrize("text", ["- no heading\n", "## Undated entry\n\n- x\n", "## Bad date - 22-12-2026\n\n- x\n",
                                  "## Only a heading - 2026-12-22\n", "## Two - 2026-12-22\n\n- x\n\n## B - 2026-12-22\n",
                                  "## Title - 2026-12-22\n\n# Top heading\n", ""])
def test_a_malformed_changelog_fragment_is_named(root, text):
    _put(root, "changes/bad.md", text)
    found = ff.problems(root)
    assert len(found) == 1 and found[0].startswith("changes/bad.md: ")


@pytest.mark.parametrize("name, text", [
    ("D8.md", "## D8 - eight\n\nEight.\n"),
    ("D8.md", "| D9 | open: nine |\n\n## D8 - eight\n\nEight.\n"),
    ("D8.md", "| D8 | open: eight |\n\nEight, with no section.\n"),
    ("D8.md", "| D8 | open: eight |\n\n## D9 - nine\n\nNine.\n"),
    ("D8.md", "| D8 | open: eight |\n\n## D8 - eight\n\nEight.\n\n## D8 again\n"),
    ("D8.md", "| D8 | open: eight |\n\n## D8 - eight\n"),
    ("D7.md", "| D7 | open: seven again |\n\n## D7 - seven again\n\nSeven.\n"),
    ("eight.md", "| D8 | open: eight |\n\n## D8 - eight\n\nEight.\n"),
])
def test_a_malformed_or_taken_deferred_fragment_is_named(root, name, text):
    _put(root, f"changes/deferred/{name}", text)
    found = ff.problems(root)
    assert len(found) == 1 and found[0].startswith(f"changes/deferred/{name}: ")


def test_an_index_row_with_no_section_is_named(root):
    _put(root, "docs/DEFERRED.md", DEFERRED.replace("| D7 | known: seven |\n", "| D7 | known: seven |\n| D5 | open |\n"))
    assert ff.problems(root) == ["docs/DEFERRED.md: index row D5 has no '## D5' section"]


def test_fold_writes_what_a_hand_edit_would_and_deletes_the_fragments(root):
    _put(root, "changes/a.md", "## A - 2026-12-21\n\n- a\n")
    _put(root, "changes/b.md", "\n## B - 2026-12-22 (note)\n\n- b\n\n")
    _put(root, "changes/deferred/D10.md", "| D10 | open: ten |\n\n## D10 - ten\n\nTen.\n")
    _put(root, "changes/deferred/D8.md", "| D8 | open: eight |\n\n## D8 - eight\n\nEight.\n")
    assert ff.fold(root) == ["changes/a.md", "changes/b.md", "changes/deferred/D10.md", "changes/deferred/D8.md"]
    log = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert log == ("# Changelog\n\nIntro.\n\n## B - 2026-12-22 (note)\n\n- b\n\n## A - 2026-12-21\n\n- a\n\n"
                   "## Old entry - 2026-12-01\n\n- old\n")
    assert (root / "docs" / "DEFERRED.md").read_text(encoding="utf-8") == (
        "# Deferred: open issues only\n\nIntro.\n\n| entry | state |\n|---|---|\n| D2 | open: two |\n"
        "| D7 | known: seven |\n| D8 | open: eight |\n| D10 | open: ten |\n\n---\n\n## D10 - ten\n\nTen.\n\n"
        "## D8 - eight\n\nEight.\n\n## D7 - seven (2026-12-01)\n\nSeven.\n\n## D2 — two\n\nTwo.\n")
    assert sorted(p.name for p in (root / "changes").rglob("*.md")) == ["README.md"]
    assert ff.problems(root) == []
    assert ff.fold(root) == []
    assert (root / "CHANGELOG.md").read_text(encoding="utf-8") == log


def test_fold_refuses_and_writes_nothing_while_a_fragment_is_malformed(root):
    _put(root, "changes/a.md", "## A - 2026-12-21\n\n- a\n")
    _put(root, "changes/deferred/D7.md", "| D7 | taken |\n\n## D7 - taken\n\nTaken.\n")
    with pytest.raises(SystemExit, match="D7.md"):
        ff.fold(root)
    assert (root / "CHANGELOG.md").read_text(encoding="utf-8") == CHANGELOG
    assert (root / "changes" / "a.md").exists()
