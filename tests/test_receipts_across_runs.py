import json

import pytest

from agent.execute.loop import run_task
from agent.kernel.receipts import run_epoch
from agent.kernel.tasks import load_task, set_status
from agent.kernel.types import TaskStatus

FINAL = '<final>{"answer": "ok"}</final>'


def _write(content):
    return '<action tool="write_file">' + json.dumps({"path": "work/a.txt", "content": content}) + "</action>"


@pytest.fixture
def free(ctx):
    ctx.config.autonomy.approve_scoped_writes = True
    return ctx


def test_a_later_run_repeats_an_action_the_first_run_made(free, task, scripted, workspace):
    free.config.limits.max_steps = 1
    scripted("cloud", _write("v1"))
    assert run_task(free, task.id).status == "max_steps"
    free.config.limits.max_steps = 6
    (workspace / "a.txt").write_text("changed by a person", encoding="utf-8")
    scripted("cloud", _write("v1"), FINAL)
    run_task(free, task.id)
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "v1"


def test_an_approved_action_asked_for_again_runs_again(ctx, task, scripted, workspace):
    ctx.config.autonomy.auto_review = False
    scripted("cloud", _write("v1"))
    parked = run_task(ctx, task.id)
    for again in (_write("v1"), FINAL):
        assert parked.status == "paused"
        (workspace / "a.txt").write_text("changed by a person", encoding="utf-8")
        ctx.resolve_approval(parked.approval_id, True)
        scripted("cloud", again)
        parked = run_task(ctx, task.id)
        assert (workspace / "a.txt").read_text(encoding="utf-8") == "v1"
    assert parked.status == "done"


def test_the_same_action_can_follow_its_approved_twin_in_one_run(free, task, workspace):
    from agent.execute.loop.dispatch import _hooked_perform

    args = {"path": "work/a.txt", "content": "v1"}
    tool = free.tools.get("write_file")
    _hooked_perform(free, task, tool, "write_file", args, 0, approval="a_1")
    (workspace / "a.txt").write_text("changed", encoding="utf-8")
    _hooked_perform(free, task, tool, "write_file", args, 0)
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "v1"


class Died(BaseException):
    pass


@pytest.mark.parametrize("paused_after", [False, True])
def test_a_run_that_died_does_not_repeat_its_action(free, tmp_path, task, scripted, monkeypatch, paused_after):
    ran = []
    monkeypatch.setattr(free.tools.get("write_file"), "fn", lambda *a, **k: (ran.append(1), {"ok": True})[1])
    scripted("cloud", _write("v1"))
    real = free.call_model

    def dies_on_the_second_call(*a, **k):
        if ran:
            raise Died
        return real(*a, **k)

    monkeypatch.setattr(free, "call_model", dies_on_the_second_call)
    with pytest.raises(Died):
        run_task(free, task.id)
    assert load_task(free.conn, task.id).status == TaskStatus.RUNNING and ran == [1]
    if paused_after:
        set_status(free.conn, free.log, load_task(free.conn, task.id), TaskStatus.PAUSED, "human requested")
    monkeypatch.setattr(free, "call_model", real)
    scripted("cloud", _write("v1"), FINAL)
    run_task(free, task.id)
    assert ran == [1]


def test_an_approved_action_that_died_midway_is_not_repeated(ctx, task, scripted, monkeypatch):
    ctx.config.autonomy.auto_review = False
    scripted("cloud", _write("v1"))
    parked = run_task(ctx, task.id)
    ctx.resolve_approval(parked.approval_id, True)
    ran = []

    def dies(*a, **k):
        ran.append(1)
        raise Died

    monkeypatch.setattr(ctx.tools.get("write_file"), "fn", dies)
    with pytest.raises(Died):
        run_task(ctx, task.id)
    scripted("cloud", FINAL)
    run_task(ctx, task.id)
    assert ran == [1]


def test_epochs_count_runs_that_ended(ctx, task):
    def to(status, reason=""):
        set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), status, reason)
        return run_epoch(ctx.conn, task.id)

    assert to(TaskStatus.RUNNING) == 0
    assert to(TaskStatus.RUNNING) == 0, "the first run died"
    to(TaskStatus.PAUSED, "human requested")
    ctx.log.append(task.id, "task.park_seed", {})
    to(TaskStatus.PAUSED, "human requested")
    second = to(TaskStatus.RUNNING)
    assert second > 0
    to(TaskStatus.DONE, "done")
    assert to(TaskStatus.RUNNING) > second
