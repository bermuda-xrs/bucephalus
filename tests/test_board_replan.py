import json

import pytest

from agent.execute.loop import run_task
from agent.kernel.integrity import IntegrityError
from agent.plan import board
from agent.plan.planner import approve_plan, draft_plan, reject_plan, verify_plan_pin

FINAL = '<final>{"answer": "ok"}</final>'


def _draft(ctx, task, objective, board=False, intent="do it"):
    ctx.backends["cloud"].queue(json.dumps({"objective": objective, "steps": [
        {"id": "1", "intent": intent, "success_criterion": "always_pass", "artifact_scope": ["work/1"]}]}))
    return draft_plan(ctx, task, board=board)


def _spec(ctx, task):
    return (board.run_dir(ctx, task.id) / "spec.md").read_text(encoding="utf-8")


def _status(ctx, task, plan):
    return [i.status for i in board.items(ctx.conn, task.id, plan)]


def test_a_rejected_board_never_runs_under_the_next_plan(ctx, task):
    reject_plan(ctx, task, _draft(ctx, task, "REJECTED", board=True), "no")
    approve_plan(ctx, task, _draft(ctx, task, "wanted"))
    verify_plan_pin(ctx, task)
    assert board.is_board(ctx, task.id) and "REJECTED" not in _spec(ctx, task) and "# wanted" in _spec(ctx, task)
    seen, real = [], board._work

    def work(c, cid):
        from agent.kernel.tasks import load_task

        seen.append(load_task(c.conn, cid).contract.goal)
        return real(c, cid)

    board._work = work
    try:
        ctx.backends["cloud"].queue(FINAL)
        assert run_task(ctx, task.id).status == "done"
    finally:
        board._work = real
    assert len(seen) == 1 and "REJECTED" not in seen[0]


def test_a_new_plan_starts_its_items_again(ctx, task):
    approve_plan(ctx, task, _draft(ctx, task, "first", board=True))
    ctx.backends["cloud"].queue(FINAL)
    run_task(ctx, task.id)
    second = _draft(ctx, task, "second", intent="something else")
    approve_plan(ctx, task, second)
    assert _status(ctx, task, second) == ["todo"]


def test_a_rejected_redraft_leaves_the_running_plan_its_progress(ctx, task):
    first = _draft(ctx, task, "first", board=True)
    approve_plan(ctx, task, first)
    ctx.backends["cloud"].queue(FINAL)
    run_task(ctx, task.id)
    reject_plan(ctx, task, _draft(ctx, task, "second"), "no")
    verify_plan_pin(ctx, task)
    assert _status(ctx, task, first) == ["done"] and "# first" in _spec(ctx, task)


def test_a_spec_edited_before_approval_is_the_one_pinned(ctx, task):
    plan = _draft(ctx, task, "first", board=True)
    p = board.run_dir(ctx, task.id) / "spec.md"
    p.write_text(_spec(ctx, task) + "\nalso keep it short\n", encoding="utf-8")
    approve_plan(ctx, task, plan)
    verify_plan_pin(ctx, task)
    p.write_text("edited later", encoding="utf-8")
    with pytest.raises(IntegrityError):
        verify_plan_pin(ctx, task)
    approve_plan(ctx, task, plan)
    verify_plan_pin(ctx, task)
    assert _spec(ctx, task) == "edited later"


def test_a_plan_without_a_board_gets_none(ctx, task):
    approve_plan(ctx, task, _draft(ctx, task, "plain"))
    assert not board.is_board(ctx, task.id) and not board.run_dir(ctx, task.id).exists()
