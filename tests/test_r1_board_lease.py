from __future__ import annotations

import json
import threading
import time

from agent.context import AgentContext
from agent.execute.loop import TaskResult, run_task
from agent.kernel.tasks import load_task, set_status
from agent.kernel.types import TaskStatus
from agent.plan import board
from agent.plan.planner import approve_plan, verify_plan_pin
from agent.plan.types import Plan, PlanStep
from conftest import make_config


def _board(ctx, task, n=3):
    plan = Plan(objective="build things", steps=[
        PlanStep(id=str(i), intent=f"item {i}", success_criterion="always_pass", artifact_scope=[f"work/{i}"])
        for i in range(1, n + 1)
    ]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return verify_plan_pin(ctx, task)


def _clock(monkeypatch, start=1000.0):
    t = {"now": start}
    monkeypatch.setattr(board, "now", lambda: t["now"])
    return t


def _lease(ctx):
    return ctx.config.limits.board_lease_seconds


def _state(ctx, task, plan):
    return [i.status for i in board.items(ctx.conn, task.id, plan)]


def _taken(ctx, task):
    return [json.loads(p) for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='board.item_taken' ORDER BY seq", (task.id,))]


def _item_of(c, cid):
    return load_task(c.conn, cid).contract.goal.split("Item ")[1].split(":")[0]


def _finish(c, cid):
    set_status(c.conn, c.log, load_task(c.conn, cid), TaskStatus.DONE)
    return TaskResult(cid, "done")


def test_the_lease_length_has_a_sensible_default(ctx):
    assert 60 <= _lease(ctx) <= 3600


def test_a_second_worker_never_works_an_item_the_first_holds_live(ctx, task, tmp_path, monkeypatch):
    plan = _board(ctx, task)
    _clock(monkeypatch)
    other = AgentContext(make_config(tmp_path))
    worked: list[tuple[str, str]] = []
    live: set[str] = set()

    def work(c, cid):
        item = _item_of(c, cid)
        assert item not in live, f"item {item} worked while another worker held it"
        live.add(item)
        worked.append((c is ctx and "a" or "b", item))
        if len(worked) == 1:
            r = board.run_board(other, task.id, worker="b")
            assert r.status == "running"
        live.discard(item)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    try:
        r = board.run_board(ctx, task.id, worker="a")
    finally:
        other.close()
    assert worked == [("a", "1"), ("b", "2"), ("b", "3")]
    assert r.status == "done" and load_task(ctx.conn, task.id).status == TaskStatus.DONE
    assert _state(ctx, task, plan) == ["done", "done", "done"]
    assert [(t["item"], t["worker"]) for t in _taken(ctx, task)] == [("1", "a"), ("2", "b"), ("3", "b")]


def test_two_threaded_workers_share_a_board_without_overlap(ctx, task, tmp_path, monkeypatch):
    plan = _board(ctx, task, n=8)
    other = AgentContext(make_config(tmp_path))
    guard, live, worked, errors = threading.Lock(), set(), [], []

    def work(c, cid):
        item = _item_of(c, cid)
        with guard:
            if item in live:
                errors.append(item)
            live.add(item)
            worked.append(item)
        time.sleep(0.01)
        with guard:
            live.discard(item)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    start = threading.Barrier(2)
    results = {}

    def worker(c, name):
        start.wait()
        results[name] = board.run_board(c, task.id, worker=name).status

    try:
        threads = [threading.Thread(target=worker, args=a) for a in ((ctx, "a"), (other, "b"))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    finally:
        other.close()
    assert errors == []
    assert sorted(worked, key=int) == [str(i) for i in range(1, 9)]
    assert _state(ctx, task, plan) == ["done"] * 8
    assert "done" in results.values()
    assert load_task(ctx.conn, task.id).status == TaskStatus.DONE


def test_an_item_whose_worker_died_is_taken_over_once_its_lease_expires(ctx, task, monkeypatch):
    plan = _board(ctx, task)
    clock = _clock(monkeypatch)
    dead = board.claim(ctx, task.id, plan, worker="dead")
    assert dead.id == "1"
    worked = []

    def work(c, cid):
        worked.append((_item_of(c, cid), cid))
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    clock["now"] += _lease(ctx) - 1
    assert board.run_board(ctx, task.id, worker="b").status == "running"
    assert [w[0] for w in worked] == ["2", "3"]
    assert _state(ctx, task, plan) == ["doing", "done", "done"]

    clock["now"] += 2
    assert board.run_board(ctx, task.id, worker="b").status == "done"
    assert worked[-1][0] == "1" and worked[-1][1] != dead.child
    assert _state(ctx, task, plan) == ["done", "done", "done"]
    assert [(t["item"], t["worker"]) for t in _taken(ctx, task)][-1] == ("1", "b")


def test_two_workers_cannot_both_take_over_one_expired_item(ctx, task, tmp_path, monkeypatch):
    plan = _board(ctx, task, n=1)
    clock = _clock(monkeypatch)
    board.claim(ctx, task.id, plan, worker="dead")
    clock["now"] += _lease(ctx) + 1
    other = AgentContext(make_config(tmp_path))
    start, got = threading.Barrier(2), {}

    def claimer(c, name):
        start.wait()
        got[name] = board.claim(c, task.id, plan, worker=name)

    try:
        threads = [threading.Thread(target=claimer, args=a) for a in ((ctx, "a"), (other, "b"))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    finally:
        other.close()
    assert sorted(v is not None for v in got.values()) == [False, True]
    assert [t["worker"] for t in _taken(ctx, task)] == ["dead", next(k for k, v in got.items() if v)]


def test_the_holder_renews_its_lease_at_each_step_so_a_long_item_is_not_taken(ctx, task, tmp_path, monkeypatch):
    plan = _board(ctx, task, n=1)
    clock = _clock(monkeypatch)
    other = AgentContext(make_config(tmp_path))
    replies = iter(['<action tool="list_dir">{"path": "work"}</action>'] * 3 + ['<final>{"answer": "ok"}</final>'])
    stolen = []

    def slow_model(prefix, tail):
        clock["now"] += _lease(ctx) * 0.6
        stolen.append(board.claim(other, task.id, plan, worker="b"))
        return next(replies)

    monkeypatch.setattr(ctx.backends["cloud"], "_responder", slow_model)
    try:
        r = board.run_board(ctx, task.id, worker="a")
    finally:
        other.close()
    assert len(stolen) == 4 and stolen == [None] * 4
    assert r.status == "done"
    assert [t["worker"] for t in _taken(ctx, task)] == ["a"]


def test_a_worker_that_lost_its_lease_stops_at_the_next_step_and_records_nothing(ctx, task, tmp_path, monkeypatch):
    plan = _board(ctx, task, n=1)
    clock = _clock(monkeypatch)
    other = AgentContext(make_config(tmp_path))
    replies = iter(['<action tool="list_dir">{"path": "work"}</action>'] * 3 + ['<final>{"answer": "ok"}</final>'])
    took = []

    def stalled_model(prefix, tail):
        if not took:
            clock["now"] += _lease(ctx) + 1
            took.append(board.claim(other, task.id, plan, worker="b"))
        return next(replies)

    monkeypatch.setattr(ctx.backends["cloud"], "_responder", stalled_model)
    try:
        r = board.run_board(ctx, task.id, worker="a")
    finally:
        other.close()
    assert took[0] is not None and took[0].id == "1"
    assert r.status == "running"
    first = _taken(ctx, task)[0]["child"]
    assert load_task(ctx.conn, first).status != TaskStatus.DONE
    assert _state(ctx, task, plan) == ["doing"]
    assert board.items(ctx.conn, task.id, plan)[0].child == took[0].child
    done = ctx.conn.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND type LIKE 'board.item_%' "
                            "AND type NOT IN ('board.item_taken', 'board.item_renewed')", (task.id,)).fetchone()[0]
    assert done == 0


def test_a_restarted_worker_resumes_its_own_claim_without_waiting(ctx, task, monkeypatch):
    plan = _board(ctx, task, n=1)
    _clock(monkeypatch)
    mine = board.claim(ctx, task.id, plan)
    worked = []

    def work(c, cid):
        worked.append(cid)
        return _finish(c, cid)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "done"
    assert worked == [mine.child] and len(_taken(ctx, task)) == 1
