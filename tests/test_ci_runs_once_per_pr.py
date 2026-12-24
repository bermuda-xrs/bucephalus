from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_a_pr_branch_is_tested_once_not_on_push_and_pull_request():
    raw = yaml.safe_load(CI.read_text(encoding="utf-8"))
    on = raw.get("on", raw.get(True))  # YAML 1.1 reads the bare key `on` as True
    assert "pull_request" in on
    assert on["push"]["branches"] == ["main"]
    assert on["push"]["paths-ignore"] == ["runs/**"]


def test_the_windows_shards_cover_the_suite_and_all_must_pass():
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    parts = jobs["windows"]["strategy"]["matrix"]["shard"]
    runs = [s.get("run", "") for s in jobs["windows"]["steps"]]
    assert parts == list(range(1, len(parts) + 1))
    assert any(f"--shard ${{{{ matrix.shard }}}}/{len(parts)}" in r for r in runs)
    gate = jobs["windows-all"]
    assert gate["name"] == "test (windows-latest)" and gate["needs"] == "windows" and gate["if"] == "always()"
    assert gate["steps"] == [{"run": 'test "${{ needs.windows.result }}" = success'}]


def test_every_system_still_lints_and_tests():
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    assert jobs["test"]["strategy"]["matrix"]["os"] == ["ubuntu-latest", "macos-latest"]
    for job in ("test", "windows"):
        runs = " ".join(s.get("run", "") for s in jobs[job]["steps"])
        assert "ruff check" in runs and "pytest -q" in runs


WORKFLOWS = sorted(CI.parent.glob("*.y*ml"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_an_action_from_outside_is_named_by_its_exact_commit(path):
    used = re.findall(r"^\s*(?:- )?uses: (.+)$", path.read_text(encoding="utf-8"), re.M)
    assert used
    loose = [u for u in used if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}  # v\d+\.\d+\.\d+", u)]
    assert not loose, "a tag can be moved to other code; write the commit, then the version as a comment"


def test_the_checks_may_only_read_the_repository():
    raw = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert raw["permissions"] == {"contents": "read"}
    assert not [name for name, job in raw["jobs"].items() if "permissions" in job]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_a_checkout_leaves_no_token_for_the_code_it_runs(path):
    steps = [s for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values() for s in job["steps"]
             if s.get("uses", "").startswith("actions/checkout@")]
    assert steps and all(s["with"]["persist-credentials"] is False for s in steps)
