from __future__ import annotations

import sqlite3

import pytest

from agent.control import conversations
from agent.kernel import sessions
from agent.kernel.events import EventLog
from agent.kernel.tasks import create_task, load_task, pause, reopen, set_status, spend, steer
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.plan.planner import Plan, PlanStep, approve_plan, load_plan, reject_plan, store_plan


class Crash(BaseException):
    pass


def _plan(ctx, task):
    return store_plan(ctx, task, Plan(objective="o", steps=[PlanStep(id="1", intent="look", success_criterion="looked")]))


def _approve(ctx, task):
    approve_plan(ctx, task, load_plan(ctx, task.id))


def _reject(ctx, task):
    reject_plan(ctx, task, load_plan(ctx, task.id), "no")


def _message(ctx, task):
    cid = ctx.conn.execute("SELECT id FROM conversations").fetchone()[0]
    conversations.add_message(ctx, cid, "hello", ["work"], None, None, preset={"name": "fast", "sha256": "0"})


def _close(ctx, task):
    sessions.close(ctx.conn, ctx.log, sessions.current(ctx.conn, task.id)["id"], "end")


BUDGET = Budget(usd=1.0, seconds=60)
CHANGES = {
    "a new task": lambda c, t: create_task(c.conn, c.log, TaskContract(goal="other"), BUDGET),
    "a new status": lambda c, t: set_status(c.conn, c.log, t, TaskStatus.RUNNING),
    "a pause": lambda c, t: pause(c.conn, t.id),
    "time spent": lambda c, t: spend(c.conn, c.log, t, 5.0),
    "a task opened again": lambda c, t: reopen(c.conn, c.log, t, "more", BUDGET),
    "a comment": lambda c, t: steer(c.conn, c.log, t.id, "shorter"),
    "a session opened": lambda c, t: sessions.open_session(c.conn, c.log, "t_free", {}),
    "a session closed": _close,
    "a plan drafted": _plan,
    "a plan approved": _approve,
    "a plan rejected": _reject,
    "a message": _message,
}
TABLES = ("tasks", "events", "sessions", "plans", "approvals", "artifacts", "conversations", "conversation_tasks")


def _all(path):
    c = sqlite3.connect(path)
    try:
        return {t: c.execute(f"SELECT * FROM {t}").fetchall() for t in TABLES}
    finally:
        c.close()


def _prepare(ctx, task, what):
    create_task(ctx.conn, ctx.log, TaskContract(goal="free"), BUDGET, task_id="t_free")
    sessions.open_session(ctx.conn, ctx.log, task.id, {})
    conversations.create(ctx.conn, "")
    if what in ("a plan approved", "a plan rejected"):
        _plan(ctx, task)
    if what == "a pause":
        set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)


@pytest.mark.parametrize("what", CHANGES)
def test_a_crash_between_a_change_and_its_record_leaves_neither(ctx, task, monkeypatch, what):
    _prepare(ctx, task, what)
    path = ctx.config.resolve_state(ctx.config.db_path)
    # every record of the change in turn: the program can stop at each of them
    for nth in range(10):
        before, real, left = _all(path), EventLog.append, [nth]

        def append(self, *a):
            if left[0] == 0:
                raise Crash
            left[0] -= 1
            return real(self, *a)

        with monkeypatch.context() as m:
            m.setattr(EventLog, "append", append)
            try:
                CHANGES[what](ctx, load_task(ctx.conn, task.id))
                break
            except Crash:
                assert _all(path) == before, f"record {nth} was lost and the change stayed"
    else:
        raise AssertionError("it never finished")
    assert nth, "this change writes no record"
    assert _all(path) != before and ctx.log.verify(task.id)[0]


def test_a_status_that_was_not_saved_is_not_shown_as_the_status(ctx, task, monkeypatch):
    monkeypatch.setattr(EventLog, "append", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    assert task.status == TaskStatus.PENDING
