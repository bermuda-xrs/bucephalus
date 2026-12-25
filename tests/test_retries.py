import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent import retries
from agent.execute.loop import run_task
from agent.kernel.tasks import load_task, set_status
from agent.kernel.types import TaskStatus
from agent.models.base import BackendError, Retryable

FINAL = '<final>{"answer": "ok"}</final>'
WRITE = '<action tool="write_file">' + json.dumps({"path": "work/a.txt", "content": "v1"}) + "</action>"


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(retries, "wait_s", lambda n, after: 0.0)


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr("agent.channel.telegram.send_to_allowed", lambda ctx, text: out.append(text))
    return out


def _told(ctx, task):
    return [json.loads(r[0]) for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE task_id=? AND kind='retry' ORDER BY rowid", (task.id,))]


def _fail(ctx, task, reason="max_steps"):
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), TaskStatus.FAILED, reason)


def _seen(ctx, monkeypatch):
    seen, real = [], ctx.call_model

    def spy(task, backend, purpose, **kw):
        seen.append(kw.get("tail") or "")
        return real(task, backend, purpose, **kw)

    monkeypatch.setattr(ctx, "call_model", spy)
    return seen


# ---- a failed task started again

def test_a_first_run_and_a_resume_are_not_retries(ctx, task, scripted, sent):
    ctx.config.autonomy.auto_review = False
    scripted("cloud", WRITE)
    parked = run_task(ctx, task.id)
    ctx.resolve_approval(parked.approval_id, True)
    scripted("cloud", FINAL)
    assert run_task(ctx, task.id).status == "done"
    assert run_task(ctx, task.id).status == "already_done"
    assert _told(ctx, task) == [] and sent == []


def test_the_harness_tells_the_user_and_the_model(ctx, task, scripted, sent, monkeypatch):
    ctx.config.autonomy.approve_scoped_writes = True
    ctx.config.limits.max_steps = 1
    scripted("cloud", WRITE)
    assert run_task(ctx, task.id).status == "max_steps"
    ctx.config.limits.max_steps = 6
    seen = _seen(ctx, monkeypatch)
    scripted("cloud", FINAL)
    assert run_task(ctx, task.id).status == "done"
    [n] = _told(ctx, task)
    assert (n["retry"], n["max"], n["stopped"]) == (1, 3, False) and "used all its steps" in n["text"]
    assert len(sent) == 1 and n["text"] in sent[0]
    assert "retry 1 of 3" in seen[0] and "used all its steps" in seen[0]
    assert "already succeeded" in seen[0] and "write_file(" in seen[0] and "work/a.txt" in seen[0]


def test_a_crash_is_named_to_both_and_its_text_is_untrusted(ctx, task, scripted, monkeypatch):
    real = ctx.call_model
    monkeypatch.setattr(ctx, "call_model", lambda *a, **k: (_ for _ in ()).throw(ValueError("odd text from a web page")))
    assert run_task(ctx, task.id).status == "crashed"
    monkeypatch.setattr(ctx, "call_model", real)
    seen = _seen(ctx, monkeypatch)
    scripted("cloud", FINAL)
    run_task(ctx, task.id)
    assert "odd text from a web page" in _told(ctx, task)[0]["text"]
    assert "it crashed" in seen[0] and "odd text from a web page" in seen[0]
    assert ctx.taint_tracker(task.id).args_taint({"text": "odd text from a web page"}).value == "untrusted"


def test_a_run_that_died_counts_as_a_retry(ctx, task, scripted):
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), TaskStatus.RUNNING)
    scripted("cloud", FINAL)
    run_task(ctx, task.id)
    assert retries.DIED in _told(ctx, task)[0]["text"]


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_the_limit_is_the_users_and_running_out_is_announced(ctx, task, scripted, sent, limit):
    ctx.config.limits.max_retries = limit
    for _ in range(limit):
        _fail(ctx, task)
        scripted("cloud", FINAL)
        assert run_task(ctx, task.id).status == "done"
    _fail(ctx, task)
    r = run_task(ctx, task.id)
    assert r.status == "retry_limit" and "limits.max_retries" in r.reason
    assert [n["stopped"] for n in _told(ctx, task)] == [False] * limit + [True] and len(sent) == limit + 1
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED
    ctx.config.limits.max_retries = limit + 1
    scripted("cloud", FINAL)
    assert run_task(ctx, task.id).status == "done"


def test_a_task_that_keeps_dying_ends_as_failed(ctx, task):
    ctx.config.limits.max_retries = 0
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id), TaskStatus.RUNNING)
    assert run_task(ctx, task.id).status == "retry_limit"
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED


def test_a_retry_gets_no_new_budget(ctx, task, scripted):
    from agent.kernel.tasks import spend

    spend(ctx.conn, ctx.log, load_task(ctx.conn, task.id), seconds=10_000)
    _fail(ctx, task, "budget_exhausted")
    scripted("cloud", FINAL)
    assert run_task(ctx, task.id).status == "budget_exhausted"


# ---- a model call

class Flaky:
    def __init__(self, ctx, fails, error=None):
        self.b, self.fails, self.tails = ctx.backends["cloud"], fails, []
        self.error = error or Retryable("the server is overloaded")

    def __getattr__(self, name):
        return getattr(self.b, name)

    def complete(self, **kw):
        self.tails.append(kw["tail"])
        if len(self.tails) <= self.fails:
            raise self.error
        self.b.queue(FINAL)
        return self.b.complete(**kw)


def test_each_retry_of_a_call_is_told_and_the_model_knows(ctx, task, sent):
    f = Flaky(ctx, 2)
    assert ctx.call_model(task, f, "step", prefix="p", tail="question").text == FINAL
    assert [n["retry"] for n in _told(ctx, task)] == [1, 2] and len(sent) == 2
    assert f.tails[0] == "question" and all(t.startswith("question") for t in f.tails)
    assert "retry 1 of 3" in f.tails[1] and "the server is overloaded" in f.tails[1] and "retry 2 of 3" in f.tails[2]
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE task_id=?", (task.id,)).fetchone()[0] == 3


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_a_call_stops_at_the_limit(ctx, task, limit):
    ctx.config.limits.max_retries = limit
    f = Flaky(ctx, 99)
    with pytest.raises(Retryable):
        ctx.call_model(task, f, "step", prefix="p", tail="q")
    assert len(f.tails) == limit + 1
    assert [n["stopped"] for n in _told(ctx, task)] == ([False] * limit + [True] if limit else [])


def test_other_errors_are_not_retried(ctx, task):
    f = Flaky(ctx, 1, BackendError("declined"))
    with pytest.raises(BackendError):
        ctx.call_model(task, f, "step", prefix="p", tail="q")
    assert len(f.tails) == 1 and _told(ctx, task) == []


def test_waits_grow_follow_the_server_and_are_capped(monkeypatch):
    monkeypatch.undo()
    assert [retries.wait_s(n, 0) for n in (1, 2, 3)] == [2, 4, 8]
    assert retries.wait_s(1, 20) == 20 and retries.wait_s(9, 0) == retries.wait_s(1, 9999) == retries.MAX_WAIT_S


@pytest.mark.parametrize("status, again", [(429, True), (500, True), (529, True), (400, False), (401, False)])
def test_the_anthropic_library_does_not_retry_behind_our_back(monkeypatch, status, again):
    from agent.config import BackendConfig
    from agent.models.anthropic import AnthropicBackend

    hits = []

    class Answer(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(1)
            self.rfile.read(int(self.headers["content-length"]))
            body = json.dumps({"type": "error", "error": {"type": "x", "message": "no"}}).encode()
            self.send_response(status)
            self.send_header("retry-after", "7")
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5", accepts_temperature=False))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
        assert b.client.max_retries == 0
        b._client = b.client.with_options(base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        with pytest.raises(Exception) as e:
            b.complete("p", "t")
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(hits) == 1 and isinstance(e.value, Retryable) is again
    assert not again or e.value.after == 7


# ---- where the user sees it

def test_every_surface_shows_the_notice(ctx, task, capsys):
    from fastapi.testclient import TestClient
    from rich.console import Console

    from agent.control.server import create_app
    from agent.schedule import cmd_notifications

    text = retries.tell(ctx, task.id, "The task", 1, "it [/b] crashed")
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.token}"})
    assert [r["text"] for r in c.get("/alerts").json()["retries"]] == [text]
    assert c.get(f"/tasks/{task.id}").json()["retries"] == [text]
    ctx.conn.execute("UPDATE notifications SET created_at=?", (time.time() - 3600,))
    ctx.conn.commit()
    assert c.get("/alerts").json()["retries"] == []
    cmd_notifications(ctx, SimpleNamespace(all=True, seen=False), Console(width=400))
    assert text in capsys.readouterr().out


def test_the_server_says_why_it_will_not_start_a_spent_task(ctx, task):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    ctx.config.limits.max_retries = 0
    _fail(ctx, task)
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.token}"})
    r = c.post(f"/tasks/{task.id}/run")
    assert r.status_code == 409 and "max_retries" in r.json()["detail"]


def test_the_command_line_prints_each_retry(ctx, task, scripted, capsys):
    from rich.console import Console

    from agent.cli import cmd_run

    _fail(ctx, task)
    scripted("cloud", FINAL)
    assert cmd_run(ctx, SimpleNamespace(task_id=task.id), Console(width=400)) == 0
    assert "retry 1 of 3" in capsys.readouterr().out
    ctx.config.limits.max_retries = 1
    _fail(ctx, task)
    assert cmd_run(ctx, SimpleNamespace(task_id=task.id), Console(width=400)) == 2
    assert "not tried again" in capsys.readouterr().out


# ---- a board item the judge sends back

@pytest.mark.parametrize("limit", [0, 2])
def test_a_board_item_is_retried_up_to_the_limit_and_told_why(ctx, task, monkeypatch, limit):
    from agent.plan import board
    from agent.plan.planner import approve_plan
    from agent.plan.types import Plan, PlanStep

    ctx.config.limits.max_retries = limit
    plan = Plan(objective="o", steps=[PlanStep(id="1", intent="i", success_criterion="always_pass", artifact_scope=["work/1"])]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    goals = []

    def work(c, cid):
        child = load_task(c.conn, cid)
        goals.append(child.contract.goal)
        c.log.append(cid, "verify.failed", {"verifier": "judge", "detail": "the total is wrong"})
        set_status(c.conn, c.log, child, TaskStatus.FAILED, "failed")
        return SimpleNamespace(status="failed", answer="", reason="", approval_id=None)

    monkeypatch.setattr(board, "_work", work)
    assert run_task(ctx, task.id).status == "failed"
    assert len(goals) == limit + 1 and "sent back" not in goals[0]
    assert all("the total is wrong" in g and f"retry {n} of {limit}" in g for n, g in enumerate(goals[1:], 1))
    assert [n["stopped"] for n in _told(ctx, task)] == ([False] * limit + [True] if limit else [])


def test_the_setting_is_in_the_config_page_and_zero_is_allowed(ctx):
    from agent.config import Limits
    from agent.control import config_page

    assert Limits().max_retries == 3
    spec = config_page.editable(ctx, {})["limits.max_retries"]
    assert spec["value"] == 3 and config_page._check("limits.max_retries", spec, 0) == 0
    with pytest.raises(config_page.Refused):
        config_page._check("limits.max_retries", spec, -1)


# ---- a board that ended with blocked items is run again

def _blocked_board(ctx, task, *after):
    from agent.plan import board
    from agent.plan.planner import approve_plan
    from agent.plan.types import Plan, PlanStep

    plan = Plan(objective="o", steps=[PlanStep(id=str(n), intent=f"part {n}", success_criterion="always_pass",
                                               artifact_scope=[f"work/{n}"], depends_on=list(d)) for n, d in enumerate(after, 1)]).seal()
    board.write_board(ctx, task, plan)
    approve_plan(ctx, task, plan)
    return lambda: [i.status for i in board.items(ctx.conn, task.id, plan)]


GONE = RuntimeError("the server went away")


def _replies(ctx, *replies):
    left = list(replies)

    def reply(prefix, tail):
        r = left.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    ctx.backends["cloud"]._responder = reply


def test_running_a_board_again_starts_its_blocked_items_again(ctx, task, sent):
    states = _blocked_board(ctx, task, [], ["1"], [])
    _replies(ctx, GONE, FINAL)
    assert run_task(ctx, task.id).status == "failed"
    assert states() == ["blocked", "blocked", "done"]
    _replies(ctx, FINAL, FINAL)
    assert run_task(ctx, task.id).status == "done"
    assert states() == ["done", "done", "done"]
    assert [n["retry"] for n in _told(ctx, task)] == [1]


def test_a_board_with_nothing_left_to_try_says_so_and_uses_no_retry(ctx, task, sent):
    states = _blocked_board(ctx, task, ["2"], ["1"])
    assert run_task(ctx, task.id).status == "failed" and states() == ["blocked", "blocked"]
    for _ in range(2):
        r = run_task(ctx, task.id)
        assert r.status == "retry_limit" and f"bucephalus plan {task.id} --board" in r.reason and "item 1" in r.reason
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED
    assert [n["stopped"] for n in _told(ctx, task)] == [True, True] and r.reason in sent[-1]
    assert not ctx.log.has(task.id, "retry.started")


def test_an_item_that_used_all_its_retries_goes_on_only_when_the_limit_is_raised(ctx, task):
    ctx.config.limits.max_retries = 1
    states = _blocked_board(ctx, task, [])
    _replies(ctx, GONE)
    run_task(ctx, task.id)
    _replies(ctx, GONE)
    assert run_task(ctx, task.id).status == "failed"
    assert run_task(ctx, task.id).status == "retry_limit"
    ctx.config.limits.max_retries = 2
    _replies(ctx, FINAL)
    assert run_task(ctx, task.id).status == "done" and states() == ["done"]
