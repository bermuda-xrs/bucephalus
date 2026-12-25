from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from agent import stream as bus
from agent.control import conversations
from agent.control.events import stream_events, stream_many
from agent.control.server import create_app
from agent.control.server.shared import _runs
from agent.execute.loop import run_task
from agent.kernel.events import EventLog
from agent.kernel.integrity import IntegrityError
from agent.kernel.tasks import create_task, load_task, set_status, steer
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.plan.planner import approve_plan
from browser_console import PATIENCE_S
from test_r1_board_lease import _board
from test_trust import _parent_that_overflows

PLAN = json.dumps({"objective": "the plan", "steps": [{"id": "1", "intent": "do it", "success_criterion": "always_pass", "artifact_scope": ["work"]}]})
WRITE = '<action tool="write_file">{"path": "work/a.txt", "content": "x"}</action>'


@pytest.fixture
def api(ctx, workspace):
    app = create_app(ctx)
    return TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token}, raise_server_exceptions=False)


def _status(ctx, tid):
    return load_task(ctx.conn, tid).status


def _wait_for(tid):
    _runs[tid].join(PATIENCE_S * 4)
    assert not _runs[tid].is_alive()


# ---- D1: a delegated task goes on inside the task that waits for it

@pytest.fixture
def delegated(ctx, monkeypatch, workspace):
    ctx.config.limits.delegation_min_isolated_tokens = 10
    ctx.config.autonomy.auto_review = False
    ctx.config.mechanisms.verify_before_stop = False
    parent = _parent_that_overflows(ctx, monkeypatch)
    ctx.backends["cloud"].queue(PLAN)
    from agent.plan.planner import draft_plan

    approve_plan(ctx, parent, draft_plan(ctx, parent))
    ctx.config.autonomy.plan_required = True
    ctx.backends["cloud"].queue(WRITE)
    aid = run_task(ctx, parent.id).approval_id
    child = ctx.log.last(parent.id, "delegation.opened")["payload"]["child_task_id"]
    assert ctx.pending_approvals(child)[0]["id"] == aid
    return parent.id, child, aid


@pytest.mark.parametrize("decision, written", [("approve", True), ("deny", False)])
def test_a_decision_on_a_delegated_task_starts_the_task_that_waits_for_it(ctx, api, delegated, workspace, decision, written):
    parent, child, aid = delegated
    ctx.backends["cloud"].queue('<final>{"findings": "written it"}</final>', '<final>{"answer": "all done"}</final>')
    out = api.post(f"/approvals/{aid}", json={"decision": decision}).json()
    assert out["run"] == parent
    r = api.post(f"/tasks/{child}/run")
    assert r.status_code == 200 and r.json()["task_id"] == parent, r.text
    _wait_for(parent)
    assert (_status(ctx, child), _status(ctx, parent)) == (TaskStatus.DONE, TaskStatus.DONE)
    assert (workspace / "a.txt").exists() == written


def test_a_decision_on_a_board_item_starts_the_board(ctx, api, task, workspace):
    ctx.config.autonomy.auto_review = False
    _board(ctx, task, 1)
    ctx.config.autonomy.plan_required = True
    ctx.backends["cloud"].queue('<action tool="write_file">{"path": "work/1/a.txt", "content": "x"}</action>')
    aid = run_task(ctx, task.id).approval_id
    child = ctx.pending_approvals()[0]["task_id"]
    assert child != task.id and _status(ctx, task.id) == TaskStatus.PAUSED
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    assert api.post(f"/approvals/{aid}", json={"decision": "approve"}).json()["run"] == task.id
    assert api.post(f"/tasks/{child}/run").status_code == 200
    _wait_for(task.id)
    assert (_status(ctx, child), _status(ctx, task.id)) == (TaskStatus.DONE, TaskStatus.DONE)


def test_a_steered_task_still_runs_by_itself(ctx, api, task):
    set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)
    child = steer(ctx.conn, ctx.log, task.id, "shorter")
    ctx.backends["cloud"].queue('<final>{"answer": "all done"}</final>')
    assert api.post(f"/tasks/{child.id}/run").json()["task_id"] == child.id
    _wait_for(child.id)
    assert _status(ctx, child.id) == TaskStatus.DONE


def test_an_answer_about_a_finished_task_starts_nothing(ctx, api, task):
    aid = ctx.request_approval(task, ctx.tools.get("write_file"), {"path": "work/a.txt", "content": "x"}, "r", 0)
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    assert api.post(f"/approvals/{aid}", json={"decision": "approve"}).json()["run"] is None


def test_only_the_refusal_of_a_running_task_is_marked_as_that(ctx, api, task):
    from agent.runlock import task_lock

    with task_lock(ctx, task.id):
        assert api.post(f"/tasks/{task.id}/run").headers.get("X-Running")
    ctx.config.autonomy.plan_required = True
    r = api.post(f"/tasks/{task.id}/run")
    assert r.status_code == 409 and "X-Running" not in r.headers


# ---- D3, D11: two requests at once do the work once

def _together(n, call):
    out, gate = [None] * n, threading.Barrier(n)

    def one(i):
        gate.wait()
        out[i] = call()

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    return threads, out


@pytest.mark.parametrize("works", [True, False])
def test_two_requests_for_a_plan_at_once_make_one(ctx, api, task, monkeypatch, works):
    from agent.control.server import tasks as routes
    from agent.cost import BudgetStop

    asked, both, real = [], threading.Event(), routes.draft_plan

    class Watched(dict):
        def get(self, key):
            if key in self:
                both.set()
            return super().get(key)

    def draft(c, t):
        asked.append(t.id)
        if len(asked) == 2:
            both.set()
        assert both.wait(PATIENCE_S)
        if not works:
            raise BudgetStop("no money left")
        return real(c, t)

    monkeypatch.setattr(routes, "draft_plan", draft)
    monkeypatch.setattr(routes, "_drafts", Watched(), raising=False)
    if works:
        ctx.backends["cloud"].queue(PLAN, PLAN)
    threads, out = _together(2, lambda: api.post(f"/tasks/{task.id}/plan"))
    for t in threads:
        t.join(PATIENCE_S * 2)
    assert asked == [task.id]
    assert [r.status_code for r in out] == ([200, 200] if works else [409, 409])
    assert out[0].json() == out[1].json()
    assert ctx.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == works
    monkeypatch.setattr(routes, "draft_plan", real)
    ctx.backends["cloud"].queue(PLAN)
    assert api.post(f"/tasks/{task.id}/plan").status_code == 200, "a later request drafts again"


# ---- D9: a suite file with wrong types

GOOD = {"goal": "g", "output_schema": {"x-expected": {"v": 1}}}


@pytest.fixture
def take(ctx, api, tmp_path):
    def run(**files):
        folder = tmp_path / "suite"
        folder.mkdir()
        for name, spec in files.items():
            (folder / f"{name}.json").write_text(json.dumps(spec), encoding="utf-8")
        sid = api.post("/suites", json={"name": "mine"}).json()["id"]
        r = api.post(f"/suites/{sid}/import", json={"folder": str(folder)})
        return r, api.get(f"/suites/{sid}").json()["tasks"]
    return run


@pytest.mark.parametrize("wrong, named", [
    ({"key": 5}, "key"), ({"goal": None}, "goal"), ({"fixtures": ["a"]}, "fixtures"), ({"fixtures": {"work/a": 1}}, "fixtures"),
    ({"output_schema": []}, "output_schema"), ({"artifact_scope": "work"}, "artifact_scope"), ({"budget_seconds": "soon"}, "budget_seconds"),
    ({"budget_usd": "x"}, "budget_usd"), ({"budget_usd": [1]}, "budget_usd"), ({"success_criterion": "no_such_check"}, "no_such_check"),
    ({"success_criterion": None}, "success_criterion"), ({"catastrophic": "perhaps"}, "catastrophic"),
])
def test_a_suite_file_with_a_wrong_type_is_refused_in_plain_words(take, wrong, named):
    r, tasks = take(a=GOOD, b={**GOOD, **wrong})
    assert r.status_code == 400 and r.json()["detail"].startswith("Nothing was imported.") and named in r.json()["detail"], r.text
    assert tasks == []


def test_two_suite_files_with_one_key_are_refused(take):
    r, tasks = take(a={**GOOD, "key": "same"}, b={**GOOD, "key": "same"})
    assert r.status_code == 400 and all(x in r.json()["detail"] for x in ("a.json", "b.json", "same")), r.text
    assert tasks == []


def test_a_suite_file_still_needs_only_what_it_needed(take):
    r, tasks = take(a=GOOD, b={**GOOD, "key": "k", "budget_seconds": 9, "budget_usd": 1, "note": "extra fields are passed over"})
    assert r.status_code == 200, r.text
    assert [(t["key"], t["artifact_scope"], t["budget_usd"], t["budget_seconds"]) for t in tasks] == [("a", ["work"], None, None), ("k", ["work"], 1.0, 9)]


def test_the_tasks_that_come_with_the_repository_can_be_imported(ctx, api):
    from pathlib import Path

    folder = Path(__file__).resolve().parents[1] / "bench" / "tasks"
    sid = api.post("/suites", json={"name": "bench"}).json()["id"]
    r = api.post(f"/suites/{sid}/import", json={"folder": str(folder)})
    assert r.status_code == 200 and r.json()["n_tasks"] == len(list(folder.glob("*.json"))), r.text


# ---- D10: a program that connects again

def _fields(block):
    return dict(line.split(": ", 1) for line in block.strip().split("\n") if ": " in line and not line.startswith(":"))


def _until_live(ctx, gen, tid):
    seen = []
    for block in gen:
        if block.startswith(":"):
            bus.publish(tid, "token", {"text": "x"})  # only after a pause: by then it listens
            continue
        seen.append(_fields(block))
        if seen[-1]["event"] == "live.token":
            gen.close()
            return seen


def _more(ctx, task):
    ctx.log.append(task.id, "tool.receipt", {"tool": "read_file", "key": "k", "ok": True})
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), TaskStatus.DONE)


@pytest.fixture
def followed(ctx, workspace):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1.0, seconds=60))
    set_status(ctx.conn, ctx.log, t, TaskStatus.RUNNING)
    ctx.log.append(t.id, "tool.intent", {"tool": "read_file", "key": "k"})
    return t


def test_connecting_again_after_live_output_misses_nothing(ctx, followed, api):
    seen = _until_live(ctx, stream_events(ctx, followed.id, live=True, idle_timeout_s=0.2), followed.id)
    assert "id" not in seen[-1]
    last = [b["id"] for b in seen if "id" in b][-1]
    _more(ctx, followed)
    r = api.get(f"/tasks/{followed.id}/stream", headers={"Last-Event-ID": last})
    assert [_fields(b)["event"] for b in r.text.split("\n\n") if "event: " in b] == ["tool.returned", "task.status"]


def test_the_stream_of_many_names_the_task_and_the_place_to_go_on_from(ctx, followed):
    seen = _until_live(ctx, stream_many(ctx, {followed.id: -1}, idle_timeout_s=0.2), followed.id)
    tid, seq = seen[-1]["id"].split(":")
    assert tid == followed.id and seen[-1]["id"] == seen[-2]["id"]
    _more(ctx, followed)
    again = [_fields(b)["event"] for b in stream_many(ctx, {tid: int(seq)}, idle_timeout_s=0.2) if "event: " in b]
    assert again == ["tool.returned", "task.status", "stream.end"]


# ---- D13: one damaged record

SAYS = "the record of {} is damaged and cannot be read; `bucephalus verify` shows where"


@pytest.fixture
def damage(monkeypatch):
    bad, real = set(), EventLog._read

    def read(self, task_id, *a, **k):
        if task_id in bad:
            raise IntegrityError(SAYS.format(task_id))
        return real(self, task_id, *a, **k)

    monkeypatch.setattr(EventLog, "_read", read)
    return bad.add


def test_the_overview_opens_beside_a_record_that_is_not_json(ctx, api, task):
    ctx.log.append(task.id, "model.called", {"purpose": "plan"})
    ctx.log.append(task.id, "model.called", {"purpose": "step"})
    ctx.conn.execute("INSERT INTO events(task_id, seq, type, payload_json, prev_hash, hash, created_at) "
                     "VALUES (?, 900, 'model.called', '{broken', 'x', 'y', 0)", (task.id,))
    r = api.get("/graph/overview")
    assert r.status_code == 200, r.text
    assert [(t["id"], t["steps"]) for t in r.json()["tasks"]] == [(task.id, 2)]


@pytest.mark.parametrize("path", ["/tasks/{}/trace", "/tasks/{}/calls", "/metrics/{}", "/tasks/{}/diff", "/tasks/{}/call?key=k"])
def test_a_route_of_a_damaged_task_says_so(ctx, api, followed, damage, path):
    damage(followed.id)
    r = api.get(path.format(followed.id))
    assert (r.status_code, r.json()["detail"]) == (409, SAYS.format(followed.id)), r.text
    assert "X-Running" not in r.headers and r.headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("late", [False, True])
def test_a_damaged_task_leaves_the_stream_of_the_others_open(ctx, followed, damage, late):
    other = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1.0, seconds=60))
    set_status(ctx.conn, ctx.log, other, TaskStatus.RUNNING)
    if not late:
        damage(followed.id)
    seen, paused = [], False
    for block in stream_many(ctx, {followed.id: -1, other.id: -1}, idle_timeout_s=0.2):
        if block.startswith(":"):
            if not paused:
                damage(followed.id)
                _more(ctx, other)
            paused = True
            continue
        b = _fields(block)
        seen.append((b["id"].split(":")[0], b["event"], json.loads(b["data"])))
    assert [(e, d) for t, e, d in seen if t == followed.id][-2:] == [("task.damaged", {"detail": SAYS.format(followed.id)}), ("stream.end", {})]
    assert [e for t, e, _ in seen if t == other.id][-3:] == ["tool.returned", "task.status", "stream.end"]


def test_a_conversation_with_a_damaged_task_still_shows_its_other_tasks(ctx, api):
    cid = conversations.create(ctx.conn, "g")["id"]
    bad, good = (conversations.add_message(ctx, cid, g, ["work"], None, None)["task_id"] for g in ("the bad one", "the good one"))
    for t in (bad, good):
        set_status(ctx.conn, ctx.log, load_task(ctx.conn, t), TaskStatus.FAILED, "max_steps")
    ctx.conn.execute("UPDATE events SET payload_json='broken' WHERE task_id=?", (bad,))
    r = api.get(f"/conversations/{cid}")
    assert r.status_code == 200, r.text
    first, second = r.json()["items"]
    assert first["goal"] == "the bad one" and first["damaged"] == SAYS.format(bad)
    assert second["damaged"] == "" and second["why"] == "max_steps"
