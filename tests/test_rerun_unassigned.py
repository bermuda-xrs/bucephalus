import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("rerun_unassigned", ROOT / "scripts" / "rerun_unassigned.py")
rerun = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rerun)

OK = {"id": 1, "name": "test (ubuntu-latest)", "conclusion": "success", "steps": [{}]}
LOST = {"id": 2, "name": "test (macos-latest)", "conclusion": "cancelled", "steps": []}
BROKE = {"id": 3, "name": "windows 1/4", "conclusion": "failure", "steps": [{}]}
PART = {"id": 2, "name": "windows 1/4", "conclusion": "cancelled", "steps": []}
GATE = {"id": 4, "name": "test (windows-latest)", "conclusion": "failure", "steps": [{}]}
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"


class GitHub:
    def __init__(self, *attempts, start=1, note=NO_RUNNER, tip="abc"):
        self.attempts, self.n, self.note, self.tip = list(attempts), start, note, tip
        self.first, self.polls, self.log = start, 0, []

    def sleep(self, seconds):
        self.log.append(seconds // 60)

    def __call__(self, path, method="GET"):
        if method == "POST":
            assert path == "actions/runs/9/rerun-failed-jobs"
            self.n, self.polls = self.n + 1, 1
            self.log.append("rerun")
            return None
        if path == "actions/runs/9":
            self.polls -= 1
            done = self.polls < 0
            return {"run_attempt": self.n, "status": "completed" if done else "queued", "head_sha": "abc",
                    "head_branch": "claude/x", "head_repository": {"full_name": "o/r"},
                    "conclusion": "failure" if done and self.jobs() != [OK] else "success"}
        if path.startswith("actions/runs/9/jobs"):
            return {"jobs": self.jobs()}
        if path == "check-runs/2/annotations":
            return [{"message": self.note}]
        if path == "/repos/o/r/branches/claude%2Fx":
            return {"commit": {"sha": self.tip}} if self.tip else None
        raise AssertionError(path)

    def jobs(self):
        return self.attempts[self.n - self.first]


def go(gh):
    said = rerun.watch(gh, 9, gh.sleep)
    return [x for x in gh.log if x != rerun.POLL // 60], said


def test_it_waits_5_then_15_then_30_minutes_and_then_gives_up():
    log, said = go(GitHub(*[[OK, LOST]] * 4))
    assert log == [5, "rerun", 15, "rerun", 30, "rerun"]
    assert "gave up" in said


def test_it_stops_once_a_rerun_passes():
    assert go(GitHub([OK, LOST], [OK]))[0] == [5, "rerun"]


@pytest.mark.parametrize("jobs", [[OK, BROKE], [LOST, BROKE], [OK]])
def test_a_real_failure_is_never_rerun(jobs):
    assert go(GitHub(jobs))[0] == []


def test_a_windows_part_with_no_machine_is_rerun_though_its_gate_failed():
    assert go(GitHub([OK, PART, GATE], [OK]))[0] == [5, "rerun"]


@pytest.mark.parametrize("jobs", [[OK, GATE], [BROKE, GATE], [PART, BROKE, GATE], [LOST, BROKE, GATE]])
def test_a_failed_gate_never_hides_a_real_failure(jobs):
    assert go(GitHub(jobs))[0] == []


def test_a_gate_that_got_no_machine_itself_is_rerun():
    assert go(GitHub([OK, GATE | {"id": 2, "conclusion": "cancelled", "steps": []}], [OK]))[0] == [5, "rerun"]


def test_the_gate_is_a_job_in_ci_that_only_sums_up_the_parts():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    gate, = [j for j in ci["jobs"].values() if j.get("name") == rerun.GATE]
    assert gate["needs"] == "windows"
    assert [s["run"] for s in gate["steps"]] == ['test "${{ needs.windows.result }}" = success']


def test_a_rerun_that_really_fails_is_not_rerun_again():
    assert go(GitHub([OK, LOST], [OK, BROKE]))[0] == [5, "rerun"]


def test_a_job_someone_cancelled_is_not_rerun():
    assert go(GitHub([OK, LOST], note="The operation was canceled."))[0] == []


@pytest.mark.parametrize("tip", ["def", None])
def test_a_branch_that_moved_or_is_gone_is_not_rerun(tip):
    assert go(GitHub([OK, LOST], tip=tip))[0] == [5]


def test_a_rerun_by_hand_during_the_wait_is_left_alone():
    gh = GitHub([OK, LOST], [OK])
    gh.sleep = lambda s: (gh.log.append(s // 60), setattr(gh, "n", 2))
    assert go(gh)[0] == [5]


def test_attempts_already_used_count():
    assert go(GitHub([OK, LOST], [OK], start=3))[0] == [30, "rerun"]
    assert go(GitHub([OK, LOST], start=4))[0] == []


def test_the_workflow_runs_our_code_only_with_the_least_permissions():
    raw = yaml.safe_load((ROOT / ".github" / "workflows" / "rerun.yml").read_text(encoding="utf-8"))
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert raw.get("on", raw.get(True)) == {"workflow_run": {"workflows": [ci["name"]], "types": ["completed"]}}
    assert raw["permissions"] == {"actions": "write", "checks": "read", "contents": "read"}
    job = raw["jobs"]["rerun"]
    assert job["if"] == "github.event.workflow_run.conclusion == 'failure'"
    assert job["timeout-minutes"] >= sum(rerun.WAITS) + len(rerun.WAITS) * rerun.LONGEST_RUN
    checkout, run = job["steps"]
    assert checkout["with"] == {"persist-credentials": False}
    assert "${{" not in run["run"]
