from __future__ import annotations

import json

import pytest

from agent.context import AgentContext
from agent.execute.loop import run_task
from agent.kernel.integrity import IntegrityError
from agent.kernel.tasks import load_task
from agent.plan import board
from agent.plan.planner import approve_plan, draft_plan
from agent.plan.types import Plan, PlanStep
from conftest import make_config


def _board(ctx, task, n=3):
    plan = Plan(objective="build three things", steps=[
        PlanStep(id=str(i), intent=f"item {i}", success_criterion="always_pass") for i in range(1, n + 1)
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
    d = _board(ctx, task)
    _finals(ctx, 3)
    real_save, calls = board._save, {"n": 0}

    def killed_after_commit(dd, items):
        if [i["status"] for i in items] == ["done", "done", "todo"]:
            raise KeyboardInterrupt("killed")
        real_save(dd, items)

    monkeypatch.setattr(board, "_save", killed_after_commit)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    assert _statuses(d) == ["done", "doing", "todo"]
    monkeypatch.setattr(board, "_save", real_save)

    real_work = board._work

    def killed_mid_work(c, cid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt("killed")
        return real_work(c, cid)

    monkeypatch.setattr(board, "_work", killed_mid_work)
    with pytest.raises(KeyboardInterrupt):
        run_task(ctx, task.id)
    assert _statuses(d) == ["done", "done", "doing"]

    r = run_task(ctx, task.id)
    assert r.status == "done"
    assert _statuses(d) == ["done", "done", "done"]
    kids = _children(ctx, task)
    assert len(kids) == 3 and all(load_task(ctx.conn, k).status.value == "done" for k in kids)
    done = [json.loads(p)["item"] for (p,) in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='board.item_done'", (task.id,))]
    assert sorted(done) == ["1", "2", "3"]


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


@pytest.mark.parametrize("bad", [
    "{not json",
    '{"items": []}',
    '[{"id": "1", "title": "x", "status": "finished"}]',
    '[{"id": "1", "title": "x", "status": "todo"}, {"id": "1", "title": "y", "status": "todo"}]',
    '[{"id": "1", "status": "todo"}]',
    '[{"id": "1", "title": "x", "status": "doing"}]',
    '[{"id": "9", "title": "not in the spec", "status": "todo"}]',
])
def test_malformed_features_json_is_rejected(ctx, task, bad):
    d = _board(ctx, task)
    (d / "features.json").write_text(bad, encoding="utf-8")
    with pytest.raises(board.BoardError):
        run_task(ctx, task.id)
    assert _children(ctx, task) == []
    assert load_task(ctx.conn, task.id).status.value == "failed"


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
