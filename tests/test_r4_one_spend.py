from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from agent.context import AgentContext
from agent.control.server import create_app
from agent.execute.loop import TaskResult
from agent.kernel.tasks import create_task, load_task, set_status, spend
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.plan import board
from conftest import make_config
from test_r1_board_lease import _board


def _api(ctx):
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    c.headers["Authorization"] = "Bearer " + app.state.token
    return c


def _calls_usd(ctx, ids=None):
    rows = ctx.conn.execute("SELECT task_id, cost_usd FROM calls WHERE billing != 'plan'").fetchall()
    return sum(r[1] or 0 for r in rows if ids is None or r[0] in ids)


def test_two_threaded_workers_never_lose_each_others_charges(ctx, task, tmp_path, monkeypatch):
    ctx.conn.execute("UPDATE tasks SET budget_json=? WHERE id=?",
                     (Budget(usd=50.0, seconds=600).model_dump_json(), task.id))
    ctx.conn.commit()
    _board(ctx, task, n=8)
    other = AgentContext(make_config(tmp_path))
    hands = []

    def work(c, cid):
        child = load_task(c.conn, cid)
        hands.append(c is ctx)
        for i in range(2):
            c.call_model(child, "cloud", "step", prefix=f"p{cid}{i} " * 50, tail="t")
        spend(c.conn, c.log, child, seconds=1.0)
        set_status(c.conn, c.log, child, TaskStatus.DONE)
        return TaskResult(cid, "done")

    monkeypatch.setattr(board, "_work", work)
    start = threading.Barrier(2)

    def worker(c, name):
        start.wait()
        board.run_board(c, task.id, worker=name)

    try:
        threads = [threading.Thread(target=worker, args=a) for a in ((ctx, "a"), (other, "b"))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    finally:
        other.close()
    assert len(hands) == 8 and any(hands) and not all(hands)
    total = _calls_usd(ctx)
    assert total > 0
    assert load_task(ctx.conn, task.id).budget.spent_seconds == pytest.approx(8.0)
    api = _api(ctx)
    row = {r["task_id"]: r for r in api.get("/tasks").json()["tasks"]}[task.id]
    assert row["spent_usd"] == pytest.approx(total)
    view = api.get(f"/tasks/{task.id}").json()
    assert view["spent_usd"] == pytest.approx(total) and view["task_usd"] == pytest.approx(total)


def test_a_child_task_view_shows_the_run_total_and_its_own_share(ctx, task):
    ctx.conn.execute("UPDATE tasks SET budget_json=? WHERE id=?",
                     (Budget(usd=50.0, seconds=600).model_dump_json(), task.id))
    ctx.conn.commit()
    child = create_task(ctx.conn, ctx.log, TaskContract(goal="c", artifact_scope=["work"]),
                        Budget(usd=50.0, seconds=600), parent_id=task.id)
    ctx.call_model(task, "cloud", "step", prefix="root " * 50, tail="t")
    ctx.call_model(child, "cloud", "step", prefix="child " * 50, tail="t")
    view = _api(ctx).get(f"/tasks/{child.id}").json()
    assert view["spent_usd"] == pytest.approx(_calls_usd(ctx))
    assert view["task_usd"] == pytest.approx(_calls_usd(ctx, {child.id}))
    assert 0 < view["task_usd"] < view["spent_usd"]


def test_a_task_saved_with_the_old_spend_copy_still_loads_and_ignores_it(ctx, task):
    ctx.conn.execute("UPDATE tasks SET budget_json=? WHERE id=?",
                     ('{"usd": 1.0, "seconds": 60, "spent_usd": 0.75, "spent_seconds": 3.0}', task.id))
    ctx.conn.commit()
    t = load_task(ctx.conn, task.id)
    assert t.budget.spent_seconds == 3.0 and "spent_usd" not in t.budget.model_dump()
    spend(ctx.conn, ctx.log, t, seconds=2.0)
    assert load_task(ctx.conn, task.id).budget.spent_seconds == 5.0
    assert _api(ctx).get(f"/tasks/{task.id}").json()["spent_usd"] == 0.0
