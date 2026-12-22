from __future__ import annotations

from pathlib import Path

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
