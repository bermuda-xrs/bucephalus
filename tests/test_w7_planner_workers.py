from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time

import pytest

from agent.execute.loop import outcome as loop
from agent.execute.loop import TaskResult, run_task
from agent.execute.tools.files import WRITE_FILE
from agent.kernel.tasks import load_task, set_status
from agent.kernel.types import TaskStatus
from agent.plan import board
from agent.plan.planner import approve_plan, verify_plan_pin
from agent.plan.types import Plan, PlanStep
from agent.runlock import RunLockBusy
from agent.security.capabilities import gate_tool_call

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(ctx, workspace):
    root = workspace.parent
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (workspace / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "work/base.txt")
    _git(root, "commit", "-q", "-m", "base")
    ctx.config.git_mode = True
    ctx.config.autonomy.approve_scoped_writes = True
    return root


def _board(ctx, task, *scopes, after=None):
    after = after or {}
    plan = Plan(objective="build things", steps=[
        PlanStep(id=str(n), intent=f"item {n}", success_criterion="always_pass", artifact_scope=list(s),
                 depends_on=after.get(str(n), []))
        for n, s in enumerate(scopes, 1)]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return verify_plan_pin(ctx, task)


def _item_of(c, cid):
    return load_task(c.conn, cid).contract.goal.split("Item ")[1].split(":")[0]


def _finish(c, cid):
    set_status(c.conn, c.log, load_task(c.conn, cid), TaskStatus.DONE)
    return TaskResult(cid, "done")


def _commit(c, cid, text=None):
    child = load_task(c.conn, cid)
    p = c.config.resolve(child.contract.artifact_scope[0]) / "f.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text or f"item {_item_of(c, cid)}\n", encoding="utf-8")
    set_status(c.conn, c.log, child, TaskStatus.DONE)
    loop.git_commit(c, child)
    return TaskResult(cid, "done")


def _events(ctx, task, kind):
    return [json.loads(p) for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type=? ORDER BY seq", (task.id, kind))]


def _status(ctx, task, plan):
    return [i.status for i in board.items(ctx.conn, task.id, plan)]


class Live:
    def __init__(self):
        self.guard, self.now, self.most, self.order = threading.Lock(), set(), 0, []

    def enter(self, item):
        with self.guard:
            self.now.add(item)
            self.order.append(item)
            self.most = max(self.most, len(self.now))

    def leave(self, item):
        with self.guard:
            self.now.discard(item)


def test_the_planner_marks_items_that_share_no_file_independent(ctx, task):
    plan = _board(ctx, task, ["work/a"], ["work/b"], ["work/a/deep"], [], ["work/c"], after={"5": ["2"]})
    coupled = board.coupling(plan)
    assert coupled["1"] == {"3", "4"}
    assert coupled["2"] == {"4", "5"}
    assert coupled["4"] == {"1", "2", "3", "5"}
    shown = {r["id"]: r for r in json.loads((board.run_dir(ctx, task.id) / "features.json").read_text(encoding="utf-8"))}
    assert shown["1"]["coupled"] == ["3", "4"]
    assert "coupled" not in shown.get("6", {})


def test_a_step_without_its_own_scope_is_coupled_with_every_item(ctx, task):
    plan = _board(ctx, task, [], ["work/b"])
    assert board.coupling(plan) == {"1": {"2"}, "2": {"1"}}


@needs_git
def test_two_independent_items_run_in_parallel_and_both_merge(ctx, task, repo, monkeypatch):
    ctx.config.limits.board_workers = 2
    plan = _board(ctx, task, ["work/a"], ["work/b"])
    both = threading.Barrier(2, timeout=10)

    def work(c, cid):
        both.wait()
        return _commit(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    run = f"bucephalus/{task.id}"
    assert _git(repo, "show", f"{run}:work/a/f.txt") == "item 1"
    assert _git(repo, "show", f"{run}:work/b/f.txt") == "item 2"
    assert sorted(m["item"] for m in _events(ctx, task, "board.item_merged")) == ["1", "2"]
    assert _status(ctx, task, plan) == ["done", "done"]
    assert _git(repo, "branch", "--show-current") == "main"


def test_items_sharing_a_file_run_in_turn(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 3
    plan = _board(ctx, task, ["work/a"], ["work/a"], ["work/a/x.txt"])
    live = Live()

    def work(c, cid):
        item = _item_of(c, cid)
        live.enter(item)
        time.sleep(0.05)
        live.leave(item)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert live.most == 1 and live.order == ["1", "2", "3"]
    assert _status(ctx, task, plan) == ["done"] * 3


def test_a_dependent_item_waits_for_the_item_it_depends_on(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 2
    _board(ctx, task, ["work/a"], ["work/b"], after={"2": ["1"]})
    live = Live()

    def work(c, cid):
        item = _item_of(c, cid)
        live.enter(item)
        time.sleep(0.05)
        live.leave(item)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert live.most == 1 and live.order == ["1", "2"]


def test_the_worker_cap_comes_from_config(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 2
    _board(ctx, task, ["work/a"], ["work/b"], ["work/c"], ["work/d"])
    live, pair = Live(), threading.Barrier(2, timeout=10)

    def work(c, cid):
        item = _item_of(c, cid)
        live.enter(item)
        if item in ("1", "2"):
            pair.wait()
        time.sleep(0.05)
        live.leave(item)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert live.most == 2 and sorted(live.order) == ["1", "2", "3", "4"]


def test_a_worker_cannot_widen_its_scope(ctx, task, monkeypatch):
    plan = _board(ctx, task, ["elsewhere"], ["work/b"])
    worked = []

    def work(c, cid):
        worked.append(_item_of(c, cid))
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "failed"
    assert worked == ["2"]
    first = board.items(ctx.conn, task.id, plan)[0]
    assert first.status == "blocked" and "widen" in first.note


def test_a_worker_gets_its_items_scope_not_the_whole_run(ctx, task, monkeypatch):
    _board(ctx, task, ["work/a"])
    scopes = []

    def work(c, cid):
        scopes.append(load_task(c.conn, cid).contract.artifact_scope)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert scopes == [["work/a"]]
    opened = _events(ctx, task, "delegation.opened")
    assert len(opened) == 1


@needs_git
def test_each_worker_works_in_its_own_worktree_off_the_run_branch(ctx, task, repo, monkeypatch):
    _board(ctx, task, ["work/a"])
    where = []

    def work(c, cid):
        where.append(load_task(c.conn, cid).contract.artifact_scope[0])
        return _commit(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert where[0].startswith(".bucephalus-worktrees/")
    assert not (repo / "work" / "a" / "f.txt").exists()
    assert _git(repo, "show", f"bucephalus/{task.id}:work/a/f.txt") == "item 1"


def test_parallel_workers_get_distinct_ids(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 2
    _board(ctx, task, ["work/a"], ["work/b"], ["work/c"], ["work/d"])
    pair = threading.Barrier(2, timeout=10)

    def work(c, cid):
        if _item_of(c, cid) in ("1", "2"):
            pair.wait()
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    first_two = {t["worker"] for t in _events(ctx, task, "board.item_taken")[:2]}
    assert len(first_two) == 2


def test_two_live_workers_with_one_id_are_refused(ctx, task, monkeypatch):
    _board(ctx, task, ["work/a"], ["work/b"])
    refused = []

    def work(c, cid):
        with pytest.raises(RunLockBusy) as e:
            board.run_board(ctx, task.id, worker="w")
        refused.append(str(e.value))
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert board.run_board(ctx, task.id, worker="w").status == "done"
    assert refused and "worker" in refused[0]
    assert {t["worker"] for t in _events(ctx, task, "board.item_taken")} == {"w"}


def test_the_planner_never_edits_code(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 2
    _board(ctx, task, ["work/a"], ["work/b"])
    seen = []

    def work(c, cid):
        seen.append(c is ctx)
        d = gate_tool_call(ctx, task, WRITE_FILE, {"path": "work/a/x.txt", "content": "x"}, phase=ctx.phase(task.id))
        seen.append(d.allowed)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert seen == [False, False, False, False]
    assert ctx.phase(task.id) == "execute"


@needs_git
def test_a_judge_fail_blocks_the_merge(ctx, task, repo, monkeypatch):
    from agent.assure.judge import JUDGE_PREFIX
    from agent.kernel.types import VerifyResult

    class Flag:
        kind, inspects = "flag", "answer"

        def check(self, artifact, contract, root=None):
            return VerifyResult(passed=True, score=1.0, observation="flag ok", verifier_id=self.kind)

    ctx.mesh.add("flag", Flag())
    ctx.config.autonomy.judge = True
    ctx.config.limits.max_steps = 3
    fail = json.dumps({"verdict": "fail", "reasons": [{"check": "flag", "why": "the file is wrong"}]})

    def respond(prefix, tail):
        if prefix == JUDGE_PREFIX:
            return fail
        if "f.txt" in tail:
            return '<final>"built"</final>'
        row = ctx.conn.execute("SELECT contract_json FROM tasks WHERE parent_id=? ORDER BY rowid DESC",
                               (task.id,)).fetchone()
        path = json.loads(row[0])["artifact_scope"][0] + "/f.txt"
        return '<action tool="write_file">' + json.dumps({"path": path, "content": "x\n"}) + "</action>"

    ctx.backends["cloud"]._responder = respond
    plan = Plan(objective="one thing", steps=[
        PlanStep(id="1", intent="item 1", success_criterion="flag", artifact_scope=["work/a"])]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    assert run_task(ctx, task.id).status == "failed"
    assert _events(ctx, task, "board.item_merged") == []
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "show", f"bucephalus/{task.id}:work/a/f.txt")


@needs_git
def test_a_merge_conflict_sends_the_item_back(ctx, task, repo, tmp_path, monkeypatch):
    plan = _board(ctx, task, ["work/a"])
    run = f"bucephalus/{task.id}"
    tries = []

    def work(c, cid):
        tries.append(cid)
        if len(tries) == 1:
            other = tmp_path / "other"
            _git(repo, "worktree", "add", "-q", str(other), run)
            (other / "work" / "a").mkdir(parents=True)
            (other / "work" / "a" / "f.txt").write_text("someone else\n", encoding="utf-8")
            _git(other, "add", "work/a/f.txt")
            _git(other, "commit", "-q", "-m", "moved under the worker")
        return _commit(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    returned = _events(ctx, task, "board.item_returned")
    assert len(returned) == 1 and "conflict" in returned[0]["reasons"]
    assert len(tries) == 2
    assert _git(repo, "show", f"{run}:work/a/f.txt") == "item 1"
    assert _status(ctx, task, plan) == ["done"]


def test_a_paused_items_lease_stops_counting_while_it_is_paused(ctx, task, monkeypatch):
    plan = _board(ctx, task, ["work/a"], ["work/b"])
    t = {"now": 1000.0}
    monkeypatch.setattr(board, "now", lambda: t["now"])
    children = []

    def pause_first(c, cid):
        children.append(cid)
        if _item_of(c, cid) == "1" and len(children) == 1:
            set_status(c.conn, c.log, load_task(c.conn, cid), TaskStatus.PAUSED, "needs approval")
            return TaskResult(cid, "paused", reason="needs approval", approval_id="a1")
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", pause_first)
    r = run_task(ctx, task.id)
    assert r.status == "paused" and r.approval_id == "a1"
    assert _status(ctx, task, plan)[0] == "paused"
    t["now"] += ctx.config.limits.board_lease_seconds * 3
    assert board.claim(ctx, task.id, plan, worker="other").id == "2"
    assert board.claim(ctx, task.id, plan, worker="other") is None
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), TaskStatus.RUNNING)
    monkeypatch.setattr(board, "_work", lambda c, cid: (children.append(cid), _finish(c, cid))[1])
    assert board.run_board(ctx, task.id, worker="other").status == "done"
    assert children[-1] == children[0]


# ---- the work of an item that is done but was not merged

def _no_commit(monkeypatch, times=99):
    from agent import gitmode

    real, left = gitmode.commit_scope, [times]

    def broken(*a, **k):
        left[0] -= 1
        if left[0] >= 0:
            raise gitmode.GitModeError("git commit-tree failed: disk full")
        return real(*a, **k)

    monkeypatch.setattr(gitmode, "commit_scope", broken)


def _notices(ctx, task):
    return [t for (t,) in ctx.conn.execute(
        "SELECT json_extract(detail_json, '$.text') FROM notifications WHERE task_id=? ORDER BY rowid", (task.id,))]


@needs_git
@pytest.mark.parametrize("retries", [0, 1])
def test_an_item_whose_commit_failed_is_not_done_and_the_user_is_told_where_it_is(ctx, task, repo, monkeypatch, retries):
    ctx.config.limits.max_retries = retries
    plan = _board(ctx, task, ["work/a"], ["work/b"], after={"2": ["1"]})
    monkeypatch.setattr(board, "_work", _commit)
    _no_commit(monkeypatch)
    r = run_task(ctx, task.id)
    assert r.status == "failed" and _status(ctx, task, plan) == ["blocked", "blocked"]
    assert _events(ctx, task, "board.item_done") == []
    child = _events(ctx, task, "board.item_blocked")[0]["child"]
    assert (repo / ".bucephalus-worktrees" / child / "work" / "a" / "f.txt").is_file()
    told = _notices(ctx, task)
    assert len(told) == retries + 1
    for text in (told[-1], r.answer):
        assert "not merged" in text and f".bucephalus-worktrees/{child}" in text and "disk full" in text


@needs_git
def test_an_item_whose_commit_failed_once_is_done_again_and_merged(ctx, task, repo, monkeypatch):
    plan = _board(ctx, task, ["work/a"])
    monkeypatch.setattr(board, "_work", _commit)
    _no_commit(monkeypatch, times=1)
    assert run_task(ctx, task.id).status == "done" and _status(ctx, task, plan) == ["done"]
    assert _git(repo, "show", f"bucephalus/{task.id}:work/a/f.txt") == "item 1"


@needs_git
def test_a_board_without_a_branch_of_its_own_does_not_call_unmerged_work_done(ctx, task, repo, monkeypatch):
    from agent import gitmode

    ctx.config.limits.max_retries = 0
    plan = _board(ctx, task, ["work/a"])
    monkeypatch.setattr(board, "_work", _commit)

    def broken(*a):
        raise gitmode.GitModeError("the branch could not be made")

    monkeypatch.setattr(gitmode, "open_branch", broken)
    assert run_task(ctx, task.id).status == "failed" and _status(ctx, task, plan) == ["blocked"]
    child = _events(ctx, task, "board.item_blocked")[0]["child"]
    assert f"branch bucephalus/{child}" in _notices(ctx, task)[-1]
    assert _git(repo, "show", f"bucephalus/{child}:work/a/f.txt") == "item 1"
