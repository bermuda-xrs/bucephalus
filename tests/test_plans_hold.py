from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from agent.control.server import create_app
from agent.execute.loop import TaskResult, run_task
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.plan import board
from agent.plan.planner import approve_plan, draft_plan, load_plan, parse_plan, reject_plan, store_plan, verify_plan_pin
from agent.plan.types import Plan, PlanStep

FINAL = '<final>{"answer": "done"}</final>'


def _task(ctx, goal="g"):
    return create_task(ctx.conn, ctx.log, TaskContract(goal=goal, artifact_scope=["work"]), Budget(usd=5.0, seconds=600))


def _plan(*steps):
    return Plan(objective="build things", steps=[
        PlanStep(id=i, intent=f"item {i}", artifact_scope=[scope], depends_on=after) for i, scope, after in steps]).seal()


def _board(ctx, task, *steps):
    plan = _plan(*steps)
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return verify_plan_pin(ctx, task)


THREE = (("1", "work/a", []), ("2", "work/b", []), ("3", "work/c", []))


def _item_of(c, cid):
    return load_task(c.conn, cid).contract.goal.split("Item ")[1].split(":")[0]


def _end(c, cid, status=TaskStatus.DONE):
    set_status(c.conn, c.log, load_task(c.conn, cid), status)
    return TaskResult(cid, status.value)


def _items(ctx, task, plan):
    return {i.id: i for i in board.items(ctx.conn, task.id, plan)}


def _states(ctx, task, plan):
    return [i.status for i in board.items(ctx.conn, task.id, plan)]


@pytest.fixture
def api(ctx, workspace):
    app = create_app(ctx)
    return TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})


@pytest.mark.parametrize("workers", [1, 2])
def test_pausing_a_board_stops_it_before_the_next_item(ctx, task, api, monkeypatch, workers):
    ctx.config.limits.board_workers = workers
    plan = _board(ctx, task, *[(str(n), "work/same", []) for n in (1, 2, 3)])
    worked = []

    def work(c, cid):
        worked.append(_item_of(c, cid))
        if len(worked) == 1:
            assert api.post(f"/tasks/{task.id}/pause").status_code == 200
        return _end(c, cid)

    monkeypatch.setattr(board, "_work", work)
    r = run_task(ctx, task.id)
    assert worked == ["1"] and r.status == "paused"
    assert load_task(ctx.conn, task.id).status == TaskStatus.PAUSED
    assert run_task(ctx, task.id).status == "done"
    assert worked == ["1", "2", "3"] and _states(ctx, task, plan) == ["done"] * 3


def _draft(ids):
    return json.dumps({"objective": "x", "steps": [{"id": i, "intent": f"do {n}"} if i else {"intent": f"do {n}"}
                                                   for n, i in enumerate(ids, 1)]})


@pytest.mark.parametrize("ids", [["1", "1"], ["1", 1], ["2", None]], ids=["same", "text-and-number", "numbered-by-us"])
def test_a_plan_with_two_steps_of_one_number_is_refused(ids):
    plan = parse_plan(_draft(ids))
    assert plan.steps == [] and "two steps" in plan.unknowns[0]


def test_a_plan_with_two_steps_of_one_number_cannot_be_approved(ctx, task):
    plan = store_plan(ctx, task, _plan(("1", "work/a", []), ("1", "work/b", [])))
    with pytest.raises(ValueError, match="two steps"):
        approve_plan(ctx, task, plan)
    assert ctx.approved_plan(task) is None


def test_drafting_a_plan_does_not_stop_another_task_from_writing(ctx, workspace):
    ctx.config.autonomy.approve_scoped_writes = True
    drafting, writing = _task(ctx, "draft me"), _task(ctx, "write now")

    def respond(prefix, tail):
        if "You are the planner" in prefix:
            run_task(ctx, writing.id)
            return _draft(["1"])
        if (workspace / "x.txt").exists():
            return FINAL
        return '<action tool="write_file">{"path": "work/x.txt", "content": "hi"}</action>'

    ctx.backends["cloud"]._responder = respond  # noqa: SLF001
    draft_plan(ctx, drafting)
    assert (workspace / "x.txt").exists(), "another task's draft made this one read-only"


def test_an_approved_plan_cannot_be_rejected(ctx, task, api):
    plan = store_plan(ctx, task, _plan(*THREE))
    approve_plan(ctx, task, plan)
    r = api.post(f"/tasks/{task.id}/plan/reject", json={"plan_id": plan.id})
    assert r.status_code == 409 and "ause" in r.json()["detail"] and "steer" in r.json()["detail"]
    with pytest.raises(ValueError, match="approved"):
        reject_plan(ctx, task, plan, "no")
    assert verify_plan_pin(ctx, task).id == plan.id
    assert not ctx.log.has(task.id, "plan.rejected")


def test_a_draft_can_still_be_rejected(ctx, task, api):
    plan = store_plan(ctx, task, _plan(*THREE))
    assert api.post(f"/tasks/{task.id}/plan/reject", json={"plan_id": plan.id}).status_code == 200
    assert ctx.approved_plan(task) is None


def _order(ctx, task, monkeypatch, *steps, fails=()):
    plan, order = _board(ctx, task, *steps), []

    def work(c, cid):
        order.append(_item_of(c, cid))
        return _end(c, cid, TaskStatus.FAILED if order[-1] in fails else TaskStatus.DONE)

    monkeypatch.setattr(board, "_work", work)
    return run_task(ctx, task.id), order, _items(ctx, task, plan)


def test_a_step_listed_before_the_one_it_depends_on_waits_for_it(ctx, task, monkeypatch):
    r, order, _ = _order(ctx, task, monkeypatch, ("1", "work/a", ["2"]), ("2", "work/b", []))
    assert order == ["2", "1"] and r.status == "done"


def test_shared_folders_and_dependencies_together_do_not_lock_the_board(ctx, task, monkeypatch):
    r, order, _ = _order(ctx, task, monkeypatch, ("1", "work/a", ["3"]), ("2", "work", []), ("3", "work/c", []))
    assert sorted(order) == ["1", "2", "3"] and order.index("3") < order.index("1") and r.status == "done"


@pytest.mark.parametrize("workers", [1, 2])
def test_a_step_whose_dependency_is_blocked_is_blocked_too(ctx, task, monkeypatch, workers):
    ctx.config.limits.board_workers = workers
    r, order, items = _order(ctx, task, monkeypatch, ("1", "work/a", []), ("2", "work/b", ["1"]), ("3", "work/c", ["2"]),
                             ("4", "work/d", []), fails=("1",))
    assert sorted(order) == ["1", "4"] and r.status == "failed"
    assert [items[i].status for i in "1234"] == ["blocked", "blocked", "blocked", "done"]
    assert "step 1" in items["2"].note and "step 2" in items["3"].note


@pytest.mark.parametrize("steps", [
    (("1", "work/a", ["2"]), ("2", "work/b", ["1"])), (("1", "work/a", ["1"]),), (("1", "work/a", ["9"]),),
], ids=["a-circle", "itself", "a-step-that-does-not-exist"])
def test_a_dependency_that_can_never_be_met_blocks_the_step(ctx, task, monkeypatch, steps):
    r, order, items = _order(ctx, task, monkeypatch, *steps)
    assert order == [] and r.status == "failed"
    assert all(i.status == "blocked" and "depends on" in i.note for i in items.values())


def test_folders_that_differ_only_in_case_are_one_folder():
    assert board.coupling(_plan(("1", "Work/a", []), ("2", "work/A/deep", []))) == {"1": {"2"}, "2": {"1"}}


def _paused_child(ctx, task, monkeypatch):
    plan = _board(ctx, task, *THREE[:1])
    ctx.config.autonomy.auto_review = False
    ctx.config.autonomy.approve_scoped_writes = False
    ctx.backends["cloud"].queue('<action tool="write_file">{"path": "work/a/x.txt", "content": "hi"}</action>', FINAL)
    r = run_task(ctx, task.id)
    assert r.status == "paused"
    ctx.resolve_approval(r.approval_id, True)
    return plan, _items(ctx, task, plan)["1"].child


def test_the_board_uses_the_result_of_its_child_run_by_hand(ctx, task, workspace, monkeypatch):
    plan, child = _paused_child(ctx, task, monkeypatch)
    assert run_task(ctx, child).status == "done"
    assert (workspace / "a" / "x.txt").read_text(encoding="utf-8") == "hi"
    n = len(ctx.backends["cloud"].calls)
    assert run_task(ctx, task.id).status == "done"
    assert len(ctx.backends["cloud"].calls) == n, "the work is not done a second time"
    item = _items(ctx, task, plan)["1"]
    assert item.status == "done" and item.child == child


def test_a_board_does_not_run_an_item_while_a_person_runs_its_child(ctx, task, workspace, monkeypatch):
    from agent.execute.loop import turn

    plan, child = _paused_child(ctx, task, monkeypatch)
    real, seen = turn._run_task, []

    def beside(c, tid, retry=None):
        seen.append(board.claim(c, task.id, plan, worker="main"))
        return real(c, tid, retry)

    monkeypatch.setattr(turn, "_run_task", beside)
    assert run_task(ctx, child).status == "done"
    assert seen == [None] and _states(ctx, task, plan) == ["paused"]


def test_edits_sent_with_an_approval_are_in_the_approved_plan(ctx, task, api):
    plan = _plan(*THREE)
    store_plan(ctx, task, plan)
    board.write_board(ctx, task, plan)
    edits = [{"id": "2", "intent": "do it another way", "artifact_scope": ["work/z"]}]
    r = api.post(f"/tasks/{task.id}/plan/approve", json={"plan_id": plan.id, "edits": edits})
    assert r.status_code == 200, r.text
    locked = verify_plan_pin(ctx, task)
    assert locked.id == r.json()["plan_id"] != plan.id
    assert locked.step("2").intent == "do it another way" and locked.step("2").artifact_scope == ["work/z"]
    assert locked.step("1") == plan.step("1")
    assert "do it another way" in (board.run_dir(ctx, task.id) / "spec.md").read_text(encoding="utf-8")
    assert load_plan(ctx, task.id).id == locked.id
    assert ctx.log.last(task.id, "plan.approved")["payload"]["edits"] == edits


@pytest.mark.parametrize("edit", [{"id": "9", "intent": "x"}, {"intent": "x"}, {"id": "1", "colour": "red"},
                                  {"id": "1", "tools": 5}], ids=["no-such-step", "no-step", "no-such-field", "bad-value"])
def test_an_edit_that_cannot_be_applied_approves_nothing(ctx, task, api, edit):
    plan = store_plan(ctx, task, _plan(*THREE))
    r = api.post(f"/tasks/{task.id}/plan/approve", json={"plan_id": plan.id, "edits": [edit]})
    assert r.status_code == 400
    assert ctx.approved_plan(task) is None and load_plan(ctx, task.id).id == plan.id


def test_storing_an_identical_plan_keeps_the_approval(ctx, task):
    plan = store_plan(ctx, task, _plan(*THREE))
    approve_plan(ctx, task, plan)
    other = store_plan(ctx, task, _plan(*THREE[:2]))
    assert load_plan(ctx, task.id).id == other.id
    store_plan(ctx, task, _plan(*THREE))
    assert ctx.approved_plan(task).id == plan.id == load_plan(ctx, task.id).id
    assert verify_plan_pin(ctx, task).id == plan.id


def test_the_plan_stored_last_is_the_newest_also_within_one_tick_of_the_clock(ctx, task, monkeypatch):
    from types import SimpleNamespace

    from agent.plan import planner

    monkeypatch.setattr(planner, "time", SimpleNamespace(time=lambda: 1_790_000_000.0))
    first = store_plan(ctx, task, _plan(*THREE))
    second = store_plan(ctx, task, _plan(*THREE[:2]))
    assert load_plan(ctx, task.id).id == second.id
    store_plan(ctx, task, _plan(*THREE))
    assert load_plan(ctx, task.id).id == first.id


def test_drafting_an_identical_board_again_keeps_what_is_done(ctx, task, monkeypatch):
    text = json.dumps({"objective": "x", "steps": [{"id": "1", "intent": "a", "artifact_scope": ["work/a"]}]})
    ctx.backends["cloud"].queue(text)
    plan = draft_plan(ctx, task, board=True)
    approve_plan(ctx, task, plan)
    monkeypatch.setattr(board, "_work", lambda c, cid: _end(c, cid))
    assert run_task(ctx, task.id).status == "done"
    ctx.backends["cloud"].queue(text)
    draft_plan(ctx, task, board=True)
    assert _states(ctx, task, plan) == ["done"]


@pytest.mark.parametrize("workers", [1, 2])
def test_a_board_that_crashes_ends_as_failed_and_uses_up_its_retries(ctx, task, monkeypatch, workers):
    from agent import schedule

    ctx.config.limits.board_workers = workers
    ctx.config.limits.max_retries = 1
    _board(ctx, task, *THREE)
    tries = []

    def crash(*a):
        tries.append(threading.get_ident())
        raise OSError("disk full")

    monkeypatch.setattr(board, "_delegate", crash)
    with pytest.raises(OSError):
        run_task(ctx, task.id)
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED
    assert "disk full" in ctx.log.last(task.id, "task.crashed")["payload"]["error"]
    n = len(tries)
    assert schedule.run_due(ctx) == [] and len(tries) == n, "nothing starts it again by itself"
    with pytest.raises(OSError):
        run_task(ctx, task.id)
    assert run_task(ctx, task.id).status == "retry_limit"
