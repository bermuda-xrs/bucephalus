from __future__ import annotations

import json
import threading

import pytest

from agent.context import AgentContext
from agent.execute.loop import run_task
from agent.kernel.integrity import IntegrityError
from agent.kernel.tasks import load_task
from agent.plan import board
from agent.plan.planner import approve_plan, draft_plan, verify_plan_pin
from agent.plan.types import Plan, PlanStep
from conftest import make_config


def _board(ctx, task, n=3):
    plan = Plan(objective="build three things", steps=[
        PlanStep(id=str(i), intent=f"item {i}", success_criterion="always_pass", artifact_scope=[f"work/{i}"])
        for i in range(1, n + 1)
    ]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return board.run_dir(ctx, task.id)


def _finals(ctx, n):
    ctx.backends["cloud"].queue(*[f'<final>{{"answer": "ok {i}"}}</final>' for i in range(n)])


def _children(ctx, task):
    return [r[0] for r in ctx.conn.execute("SELECT id FROM tasks WHERE parent_id=?", (task.id,))]


def _statuses(d):
    return [i["status"] for i in json.loads((d / "features.json").read_text(encoding="utf-8"))]


def _state(ctx, task):
    return [i.status for i in board.items(ctx.conn, task.id, verify_plan_pin(ctx, task))]


def test_board_lives_in_the_data_folder_runs_dir(ctx, task):
    d = _board(ctx, task)
    assert d == ctx.config.resolve_state("runs") / task.id
    assert {p.name for p in d.iterdir()} == {"spec.md", "features.json", "progress.md"}
    assert "- 1: always_pass" in (d / "spec.md").read_text(encoding="utf-8")


def test_planner_writes_the_board_when_asked(ctx, task, scripted):
    scripted("cloud", json.dumps({"objective": "x", "steps": [
        {"id": "a", "intent": "do a", "success_criterion": "always_pass"}]}))
    draft_plan(ctx, task, board=True)
    assert _statuses(board.run_dir(ctx, task.id)) == ["todo"]


def test_kill_mid_cycle_and_resume_loses_and_duplicates_nothing(ctx, task, monkeypatch):
    _board(ctx, task)
    _finals(ctx, 3)
    real_render, calls = board._render, {"n": 0}

    def killed_after_commit(c, tid, its, *marks):
        if [i.status for i in its] == ["done", "done", "todo"]:
            raise KeyboardInterrupt("killed")
        real_render(c, tid, its, *marks)

    monkeypatch.setattr(board, "_render", killed_after_commit)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    assert _state(ctx, task) == ["done", "done", "todo"]
    monkeypatch.setattr(board, "_render", real_render)

    real_work = board._work

    def killed_mid_work(c, cid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt("killed")
        return real_work(c, cid)

    monkeypatch.setattr(board, "_work", killed_mid_work)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    assert _state(ctx, task) == ["done", "done", "doing"]

    r = run_task(ctx, task.id)
    assert r.status == "done"
    assert _statuses(board.run_dir(ctx, task.id)) == ["done", "done", "done"]
    kids = _children(ctx, task)
    assert len(kids) == 3 and all(load_task(ctx.conn, k).status.value == "done" for k in kids)
    done = [json.loads(p)["item"] for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='board.item_done'", (task.id,))]
    assert sorted(done) == ["1", "2", "3"]


def test_two_claimers_on_one_board_never_take_the_same_item(ctx, task, tmp_path):
    _board(ctx, task, n=8)
    plan = verify_plan_pin(ctx, task)
    other = AgentContext(make_config(tmp_path))
    start, got = threading.Barrier(2), {"a": [], "b": []}

    def claimer(c, key):
        start.wait()
        while (item := board.claim(c, task.id, plan, worker=key)) is not None:
            got[key].append(item.id)

    try:
        workers = [threading.Thread(target=claimer, args=a) for a in ((ctx, "a"), (other, "b"))]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
    finally:
        other.close()
    taken = got["a"] + got["b"]
    assert sorted(taken, key=int) == [str(i) for i in range(1, 9)]
    assert _state(ctx, task) == ["doing"] * 8


def test_a_crash_between_claim_and_child_start_resumes_the_claimed_item(ctx, task, monkeypatch):
    _board(ctx, task)
    _finals(ctx, 3)
    real_delegate = board._delegate

    def die(*a):
        raise KeyboardInterrupt("killed")

    monkeypatch.setattr(board, "_delegate", die)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    monkeypatch.setattr(board, "_delegate", real_delegate)
    assert _state(ctx, task) == ["doing", "todo", "todo"] and _children(ctx, task) == []
    assert run_task(ctx, task.id).status == "done"
    taken = [json.loads(p) for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='board.item_taken' ORDER BY seq", (task.id,))]
    assert [t["item"] for t in taken] == ["1", "2", "3"]
    assert sorted(_children(ctx, task)) == sorted(t["child"] for t in taken)


def test_fresh_start_reads_the_board_and_continues(ctx, task, tmp_path, monkeypatch):
    d = _board(ctx, task)
    _finals(ctx, 1)
    real_work = board._work

    def one_then_die(c, cid):
        if _statuses(d).count("done") == 1:
            raise KeyboardInterrupt("context full")
        return real_work(c, cid)

    monkeypatch.setattr(board, "_work", one_then_die)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    monkeypatch.setattr(board, "_work", real_work)
    assert "## Done\n- 1: item 1" in (d / "progress.md").read_text(encoding="utf-8")

    fresh = AgentContext(make_config(tmp_path))
    try:
        _finals(fresh, 2)
        assert run_task(fresh, task.id).status == "done"
        assert _statuses(d) == ["done", "done", "done"]
        assert len(_children(fresh, task)) == 3
    finally:
        fresh.close()


@pytest.mark.parametrize("edit", [
    "{not json",
    '[{"id": "1", "title": "x", "status": "done"}, {"id": "2", "title": "y", "status": "done"}, '
    '{"id": "3", "title": "z", "status": "done"}]',
])
def test_a_hand_edited_features_json_does_not_change_state(ctx, task, edit):
    d = _board(ctx, task)
    (d / "features.json").write_text(edit, encoding="utf-8")
    _finals(ctx, 3)
    assert run_task(ctx, task.id).status == "done"
    assert len(_children(ctx, task)) == 3
    assert _statuses(d) == ["done", "done", "done"]


def test_edited_spec_fails_the_pin_and_stops_the_run(ctx, task):
    d = _board(ctx, task)
    spec = d / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8").replace("always_pass", "nothing"), encoding="utf-8")
    _finals(ctx, 3)
    with pytest.raises(IntegrityError, match="spec.md"):
        run_task(ctx, task.id)
    assert _children(ctx, task) == []
    assert load_task(ctx.conn, task.id).status.value == "failed"


def test_a_crashed_board_run_is_picked_up_by_the_supervisor(ctx, task, monkeypatch):
    from agent import schedule

    d = _board(ctx, task)
    _finals(ctx, 3)
    real_work = board._work

    def die(c, cid):
        raise KeyboardInterrupt("killed")

    monkeypatch.setattr(board, "_work", die)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    monkeypatch.setattr(board, "_work", real_work)
    assert [r["status"] for r in schedule.run_due(ctx)] == ["done"]
    assert _statuses(d) == ["done", "done", "done"]
