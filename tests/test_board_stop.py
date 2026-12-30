from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from agent.config import BackendConfig
from agent.control.server import create_app
from agent.execute.loop import TaskResult, run_task
from agent.kernel.events import EventLog
from agent.kernel.tasks import load_task, set_status
from agent.kernel.types import TaskStatus
from agent.plan import board
from agent.plan.planner import approve_plan, verify_plan_pin
from agent.plan.types import Plan, PlanStep


def _plan(*steps):
    return Plan(objective="build things", steps=[
        PlanStep(id=i, intent=f"item {i}", artifact_scope=[scope], depends_on=after) for i, scope, after in steps]).seal()


def _board(ctx, task, *steps):
    plan = _plan(*steps)
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return verify_plan_pin(ctx, task)


def _end(c, cid, status=TaskStatus.DONE):
    set_status(c.conn, c.log, load_task(c.conn, cid), status)
    return TaskResult(cid, status.value)


def _items(ctx, task, plan):
    return {i.id: i for i in board.items(ctx.conn, task.id, plan)}


def test_after_ctrl_c_the_workers_of_a_board_take_nothing_more(ctx, task, monkeypatch):
    ctx.config.limits.board_workers = 2
    _board(ctx, task, ("1", "work/a", []), ("2", "work/b", []), ("3", "work/c", []))
    started, free, lock, n = threading.Event(), threading.Event(), threading.Lock(), {"k": 0}
    made, RealThread = [], threading.Thread

    class BoardThread(RealThread):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            if self.name.startswith("board-"):
                made.append(self)

        def join(self, timeout=None):
            if not self.name.startswith("board-"):
                return super().join(timeout)
            assert started.wait(10)
            raise KeyboardInterrupt

    def work(c, cid):
        with lock:
            n["k"] += 1
            if n["k"] >= 2:
                started.set()
        assert free.wait(10)
        return _end(c, cid)

    monkeypatch.setattr(threading, "Thread", BoardThread)
    monkeypatch.setattr(board, "_work", work)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_task(ctx, task.id)
        assert made and all(t.daemon for t in made)
    finally:
        free.set()
        for t in made:
            RealThread.join(t, 10)
        assert not any(t.is_alive() for t in made)
    assert n["k"] == 2, "a worker took another item after Ctrl+C"


def test_an_error_of_the_final_move_does_not_hide_an_error_of_the_run(ctx, task, monkeypatch):
    plan = _board(ctx, task, ("1", "work/a", []))
    item = board.claim(ctx, task.id, plan)
    board._settle(ctx, task.id, plan, item, "paused", {"reason": "needs you"})
    child = type("Child", (), {"id": item.child, "parent_id": task.id})()
    real = EventLog.append

    def append(self, task_id, etype, payload):
        if etype == "board.item_paused":
            raise RuntimeError("move failed")
        return real(self, task_id, etype, payload)

    monkeypatch.setattr(EventLog, "append", append)
    with pytest.raises(ValueError, match="from the run"):
        with board.by_hand(ctx, child):
            raise ValueError("from the run")
    assert _items(ctx, task, plan)["1"].status == "doing"


def test_a_local_profile_says_to_start_with_a_mixed_config(ctx):
    ctx.config.backends["claude"] = BackendConfig(kind="mock", model="m", api_key_env="ANTHROPIC_API_KEY")
    ctx.config.profile = "local"
    app = create_app(ctx)
    api = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    r = api.put("/keys/ANTHROPIC_API_KEY", json={"value": "sk-x"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "--profile" not in detail
    assert "mixed" in detail and "config.yaml" in detail
