from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from agent import cli, retries
from agent import schedule as sched
from agent.context import AgentContext
from agent.control.server import create_app
from agent.cost import BudgetStop
from agent.execute import cli as execute_cli
from agent.execute.loop import run_task
from agent.kernel.integrity import verify_all
from agent.kernel.tasks import create_task, load_task, set_status, steer
from agent.kernel.types import Budget, TaskContract, TaskStatus, TokenUsage
from conftest import child_asks, make_config, record_call

CHILD_ENV = {**os.environ, "PYTHONPATH": str(Path(sched.__file__).parents[1])}
FINAL = '<final>{"answer": "done"}</final>'


@pytest.fixture
def api(ctx, workspace):
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    c.headers["Authorization"] = "Bearer " + app.state.token
    return c


def _base() -> float:
    d = datetime.now().replace(minute=0, second=0, microsecond=0)
    return (d - timedelta(hours=3)).timestamp()


def _sched(ctx, spec="* * * * *", created=None, goal="summarise the work folder", budget=None, scope=("work",)):
    return sched.add(ctx.conn, spec, TaskContract(goal=goal, artifact_scope=list(scope)),
                     budget or Budget(usd=1.0, seconds=600), now=created, anchor=ctx.anchor)


def _actions(out):
    return [r["action"] for r in out]


def _statuses(ctx) -> list[str]:
    return [r[0] for r in ctx.conn.execute("SELECT status FROM tasks WHERE origin='schedule' ORDER BY created_at, rowid")]


def _notices(ctx, kind: str) -> list[str]:
    return [n["detail"]["text"] for n in sched.notifications(ctx.conn) if n["kind"] == kind]


# ---- M2: a budget of 0 is free models only

def _task_usd(ctx) -> float:
    return json.loads(ctx.conn.execute("SELECT budget_json FROM tasks ORDER BY rowid DESC LIMIT 1").fetchone()[0])["usd"]


def _schedule_usd(ctx) -> float:
    return json.loads(sched.active(ctx.conn)[-1]["budget_json"])["usd"]


def _new(ctx, api, usd):
    cli.cmd_new(ctx, SimpleNamespace(goal="g", criterion="always_pass", scope=["work"], usd=usd, seconds=None), Console())
    return _task_usd(ctx)


def _exec(ctx, api, usd):
    ctx.backends["cloud"].queue(FINAL)
    execute_cli.cmd_exec(ctx, SimpleNamespace(goal="g", criterion="always_pass", scope=["work"], usd=usd, seconds=None,
                                              output_format="text", approve_plan=False), Console())
    return _task_usd(ctx)


def _post_task(ctx, api, usd):
    assert api.post("/tasks", json={"goal": "g", "budget_usd": usd}).status_code == 200
    return _task_usd(ctx)


def _schedule_add(ctx, api, usd):
    assert sched.cmd_schedule(ctx, SimpleNamespace(action="add", spec="0 9 * * *", goal="g", scope=None, budget_usd=usd,
                                                   budget_seconds=None), Console()) == 0
    return _schedule_usd(ctx)


def _post_schedule(ctx, api, usd):
    assert api.post("/schedules", json={"spec": "0 9 * * *", "goal": "g", "budget_usd": usd}).status_code == 200
    return _schedule_usd(ctx)


def _put_schedule(ctx, api, usd):
    sid = _sched(ctx, budget=Budget(usd=ctx.config.limits.default_task_budget_usd, seconds=600))
    assert api.put(f"/schedules/{sid}", json={"spec": "0 9 * * *", "goal": "g", "budget_usd": usd}).status_code == 200
    return _schedule_usd(ctx)


@pytest.mark.parametrize("make", [_new, _exec, _post_task, _schedule_add, _post_schedule, _put_schedule])
def test_a_budget_of_0_stays_0_and_no_budget_is_the_default(ctx, api, make):
    assert make(ctx, api, 0.0) == 0.0
    assert make(ctx, api, None) == ctx.config.limits.default_task_budget_usd


def test_a_budget_of_0_never_starts_a_paid_call_but_runs_free_models(ctx, workspace):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=0.0, seconds=600))
    with pytest.raises(BudgetStop, match="free models only"):
        ctx.call_model(t, "cloud", "step", prefix="p", tail="t")
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
    ctx.call_model(t, "local", "step", prefix="p", tail="t")
    ctx.config.cost.run_budget_usd = 0.0
    record_call(ctx.conn, t.id, "cloud", "step", TokenUsage(), 0.01, 1)
    ctx.call_model(t, "local", "step", prefix="p", tail="t")


def test_a_paid_plan_on_a_budget_of_0_says_why_in_the_console(ctx, api):
    tid = api.post("/tasks", json={"goal": "g", "budget_usd": 0}).json()["task_id"]
    r = api.post(f"/tasks/{tid}/plan")
    assert r.status_code == 409 and "free models only" in r.json()["detail"]


def test_a_preset_can_hold_a_budget_of_0(ctx, api):
    assert api.put("/presets/free", json={"budget_usd": 0}).status_code == 200
    assert api.put("/presets/free", json={"budget_usd": -1}).status_code == 400
    assert api.get("/presets").json()["presets"][0]["body"]["budget_usd"] == 0


def test_the_config_page_accepts_a_default_budget_of_0_and_flags_the_way_back_up(ctx):
    from agent.control import config_page

    path = "limits.default_task_budget_usd"
    assert config_page._check(path, {"kind": "float"}, 0) == 0.0  # noqa: SLF001
    with pytest.raises(config_page.Refused):
        config_page._check(path, {"kind": "float"}, -1)  # noqa: SLF001
    raw = {"limits": {"default_task_budget_usd": 0}}
    assert [x["path"] for x in config_page._loosens(ctx, raw, raw, {path: 5.0})] == [path]  # noqa: SLF001


# ---- P9: a run that died frees its slot; a slow one is left alone

HANGS = """
import sys, time
sys.path[:0] = [{tests!r}]
from pathlib import Path
from conftest import make_config
from agent import schedule
from agent.context import AgentContext
c = AgentContext(make_config(Path(sys.argv[1])))
def hang(p, t):
    print("working", flush=True)
    time.sleep(120)
c.backends["cloud"]._responder = hang
schedule.run_due(c)
"""


def test_a_scheduled_run_that_died_is_run_again_and_a_slow_one_is_not_taken_over(ctx, tmp_path):
    base = _base()
    _sched(ctx, created=base)
    [fired] = sched.tick(ctx, now=base + 65)
    p = subprocess.Popen([sys.executable, "-c", HANGS.format(tests=os.path.dirname(__file__)), str(tmp_path)],
                         stdout=subprocess.PIPE, text=True, env=CHILD_ENV)
    try:
        assert p.stdout.readline().strip() == "working"
        assert _statuses(ctx) == ["running"]
        assert sched.run_due(ctx) == [], "a slow run that is alive keeps its task"
        assert _actions(sched.tick(ctx, now=base + 125)) == ["missed"]
    finally:
        from agent.proc import kill_tree

        kill_tree(p.pid)
        p.wait(20)
        p.stdout.close()
    ctx.backends["cloud"].queue(FINAL)
    assert [(r["task_id"], r["status"]) for r in sched.run_due(ctx)] == [(fired["task_id"], "done")]
    assert any("retry 1 of" in t for t in _notices(ctx, "retry")), "the user is told"
    assert _actions(sched.tick(ctx, now=base + 185)) == ["fired"], "and the schedule goes on"


def test_a_scheduled_run_that_keeps_dying_gives_its_slot_back_after_the_retries(ctx):
    ctx.config.limits.max_retries = 0
    base = _base()
    _sched(ctx, created=base)
    [fired] = sched.tick(ctx, now=base + 65)
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, fired["task_id"]), TaskStatus.RUNNING)
    sched.run_due(ctx)
    assert _statuses(ctx) == ["failed"]
    assert _actions(sched.tick(ctx, now=base + 125)) == ["fired"]


# ---- P10: the hour that comes twice

CLOCK = """
import sys
from datetime import datetime
from agent.schedule import Cron
first = datetime(2026, 11, 1, 0, 0).timestamp()
assert datetime.fromtimestamp(first + 2 * 3600).fold == 1, "this zone has no clock change that night"
def walk(spec, t, n):
    c, out = Cron.parse(spec), []
    for _ in range(n):
        t = c.next_after(t)
        out.append(round((t - first) / 60))
    return out
print(walk("*/30 * * * *", first, 7))
print(walk("30 1 * * *", first, 2))
print(walk("50 * * * *", first + 3600, 3))
spring = datetime(2026, 3, 8, 0, 0).timestamp()
print(round((Cron.parse("30 2 * * *").next_after(spring) - spring) / 60))
for spec in ("*/30 * * * *", "50 * * * *", "30 1 * * *", "50 1 * * *", "7 */2 * * *", "20 * * * 0"):
    c = Cron.parse(spec)
    for start in (first, spring):
        slots, t = [], start - 86400
        while t < start + 2 * 86400:
            t = c.next_after(t)
            slots.append(t)
        for m in range(0, 1500, 7):
            now = start + m * 60
            want = max((s for s in slots if s <= now), default=None)
            assert c.last_at_or_before(now, start - 86400) == want, (spec, start, m)
print("both ways agree")
"""


def test_the_hour_that_comes_twice_in_autumn_runs_twice_and_a_fixed_time_runs_once(tmp_path):
    r = subprocess.run([sys.executable, "-c", CLOCK], capture_output=True, text=True, timeout=120,
                       env={**CHILD_ENV, "TZ": "EST5EDT" if os.name == "nt" else "EST5EDT,M3.2.0,M11.1.0"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["[30, 60, 90, 120, 150, 180, 210]", "[90, 1590]", "[110, 170, 230]", "150",
                                     "both ways agree"]


# ---- P11: a long run does not hold the other schedules up

def test_a_long_run_does_not_make_another_schedule_miss_its_time(ctx, monkeypatch):
    release, long_running, stop = threading.Event(), threading.Event(), threading.Event()

    def answer(prefix, tail):
        if "the long one" in prefix + tail:
            long_running.set()
            release.wait(30)
        return FINAL

    ctx.backends["cloud"]._responder = answer  # noqa: SLF001
    base = _base()
    clock = [base + 65]
    _sched(ctx, created=base, goal="the long one", spec="1 * * * *")
    short = _sched(ctx, created=base, goal="the short one", spec="6 * * * *")
    real_tick = sched.tick
    monkeypatch.setattr(sched, "tick", lambda c: real_tick(c, now=clock[0]))
    monkeypatch.setattr(sched, "time", SimpleNamespace(time=time.time, sleep=lambda s: nap(s)))
    out = []

    def nap(_s):
        if long_running.wait(20):
            clock[0] = base + 365
        if any(r.get("task_id") and r.get("status") == "done" for r in out) or stop.is_set():
            raise SystemExit
        time.sleep(0.05)

    loop = threading.Thread(target=lambda: _until_exit(lambda: sched.supervise(ctx, tick_s=0, report=out.append)))
    loop.start()
    try:
        loop.join(30)
        assert not loop.is_alive(), "the supervisor waits for the long run"
        done = [r["task_id"] for r in out if r.get("status") == "done"]
        assert done and [r["task_id"] for r in out if r.get("action") == "fired" and r["schedule_id"] == short] == done
        assert not [r for r in out if r.get("action") == "missed"]
    finally:
        stop.set()
        release.set()
        loop.join(30)
        _join_runs()


def _until_exit(fn) -> None:
    try:
        fn()
    except SystemExit:
        pass


def _join_runs() -> None:
    for t in threading.enumerate():
        if t.name.startswith("run-t_"):
            t.join(30)


# ---- P12: two schedulers, one run

def test_two_schedulers_run_one_task_once(ctx, tmp_path, monkeypatch):
    base = _base()
    _sched(ctx, created=base)
    [fired] = sched.tick(ctx, now=base + 65)
    other = AgentContext(make_config(tmp_path))
    try:
        ctx.backends["cloud"].queue("not an answer")
        ctx.config.limits.max_steps = 1
        other.backends["cloud"].queue(FINAL)
        listed = sched.runnable(other.conn)
        assert listed == [fired["task_id"]]
        assert [r["status"] for r in sched.run_due(ctx)] == ["max_steps"]
        real, first = sched.runnable, []
        monkeypatch.setattr(sched, "runnable", lambda conn: real(conn) if first else first.append(1) or listed)
        assert sched.run_due(other) == [], "the second one listed the task before the first one ran it"
        assert _statuses(ctx) == ["failed"] and not _notices(ctx, "retry")
    finally:
        other.close()


def test_a_run_by_hand_at_the_moment_the_clock_fires_is_one_run(ctx, tmp_path, monkeypatch):
    base = _base()
    sid = _sched(ctx, created=base)
    other = AgentContext(make_config(tmp_path))
    real, calls = sched._unfinished, []  # noqa: SLF001

    def late(conn, s):
        before = real(conn, s)
        if not calls:
            calls.append(1)
            assert _actions(sched.tick(other, now=base + 65)) == ["fired"]
        return before

    monkeypatch.setattr(sched, "_unfinished", late)
    try:
        with pytest.raises(sched.Busy):
            sched.run_now(ctx, sid, now=base + 66)
        assert _statuses(ctx) == ["pending"]
    finally:
        other.close()


# ---- P13: a run and its record are saved together

def _dies(*_a, **_k):
    raise KeyboardInterrupt


def test_a_crash_while_a_schedule_fires_neither_loses_nor_doubles_the_run(ctx, monkeypatch):
    base = _base()
    _sched(ctx, created=base)
    for where, name in ((sched, "create_task"), (type(ctx.log), "append")):
        with monkeypatch.context() as m:
            m.setattr(where, name, _dies)
            with pytest.raises(KeyboardInterrupt):
                sched.tick(ctx, now=base + 65)
        assert _statuses(ctx) == []
    out = sched.tick(ctx, now=base + 70)
    assert _actions(out) == ["fired"] and out[0]["occurrence"] == base + 60
    assert _statuses(ctx) == ["pending"]


def test_a_crash_while_a_schedule_is_edited_leaves_the_old_one_whole(ctx, monkeypatch):
    sid = _sched(ctx)
    monkeypatch.setattr(ctx.anchor, "record", _dies)
    with pytest.raises(KeyboardInterrupt):
        sched.replace(ctx.conn, sid, "0 9 * * 1", TaskContract(goal="x"), Budget(usd=1.0, seconds=60), anchor=ctx.anchor)
    with pytest.raises(KeyboardInterrupt):
        _sched(ctx)
    assert [s["id"] for s in sched.active(ctx.conn)] == [sid]


def test_a_stored_schedule_that_makes_no_task_is_paused_and_told_not_a_crash_at_every_wake(ctx):
    base = _base()
    bad = sched.add(ctx.conn, "* * * * *", TaskContract(goal="g", success_criterion="json_schema", output_schema={"type": "nonsense"}),
                    Budget(usd=1.0, seconds=60), now=base, anchor=ctx.anchor)
    good = _sched(ctx, created=base)
    out = sched.tick(ctx, now=base + 65)
    assert [(r["schedule_id"], r["action"]) for r in out] == [(bad, "invalid"), (good, "fired")]
    assert sched.get(ctx.conn, bad)["paused_at"] and len(_notices(ctx, "schedule")) == 1


# ---- P14: a schedule without a seal does not run

def test_a_schedule_without_a_seal_never_runs_and_the_user_is_told(ctx, api):
    base = _base()
    sid = _sched(ctx, created=base)
    ctx.conn.execute("UPDATE schedules SET id='c_unsealed' WHERE id=?", (sid,))
    assert _actions(sched.tick(ctx, now=base + 65)) == ["tampered"]
    assert sched.run_now(ctx, "c_unsealed", now=base + 90)["action"] == "tampered"
    assert _statuses(ctx) == [] and sched.get(ctx.conn, "c_unsealed")["paused_at"]
    assert ctx.anchor.latest("schedule:c_unsealed") is None, "looking at it does not seal it"
    assert any("c_unsealed" in t for t in _notices(ctx, "schedule"))
    assert [f for f in verify_all(ctx.conn, ctx.log, ctx.anchor) if f["task_id"] == "schedule:c_unsealed"]
    assert api.get("/panels/schedules").json()["schedules"][0]["sealed"] is False


# ---- P15: an edit keeps what the page does not show

def test_an_edit_in_the_console_keeps_the_settings_the_page_does_not_show(ctx, api):
    sid = _sched(ctx, budget=Budget(usd=3.0, seconds=7200), scope=("work", "notes"))
    r = api.put(f"/schedules/{sid}", json={"spec": "0 9 * * 1", "goal": "a new goal", "scope": "reports"})
    assert r.status_code == 200
    [row] = sched.active(ctx.conn)
    contract, budget = json.loads(row["contract_json"]), json.loads(row["budget_json"])
    assert (contract["goal"], contract["artifact_scope"]) == ("a new goal", ["reports", "notes"])
    assert (budget["usd"], budget["seconds"]) == (3.0, 7200)
    assert row["spec"] == "0 9 * * 1"


def test_an_edit_does_not_seal_the_hidden_settings_of_a_schedule_that_was_changed(ctx, api):
    sid = _sched(ctx)
    ctx.conn.execute("UPDATE schedules SET budget_json=replace(budget_json, '600', '86400') WHERE id=?", (sid,))
    r = api.put(f"/schedules/{sid}", json={"spec": "0 9 * * 1", "goal": "g", "scope": "work"})
    assert r.status_code == 409 and "add it again" in r.json()["detail"]
    assert [s["id"] for s in sched.active(ctx.conn)] == [sid]


# ---- Z41: the 80% notice reaches a person, once

def test_the_80_percent_notice_reaches_the_console_and_telegram_once_per_run(ctx, workspace, monkeypatch):
    from agent.cost import Price
    from agent.tokens import count_tokens

    sent = []
    monkeypatch.setattr("agent.channel.telegram.send_to_allowed", lambda c, text: sent.append(text))
    b = ctx.backends["cloud"]
    b._responder = lambda p, t: "xxxx"  # noqa: SLF001
    b.price = Price(output=1e6)
    usd = count_tokens("xxxx") * 10.0
    root = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=usd, seconds=600))
    child = create_task(ctx.conn, ctx.log, TaskContract(goal="part"), Budget(usd=usd, seconds=600), parent_id=root.id)
    for i in range(7):
        ctx.call_model(root, "cloud", "step", prefix="p", tail=str(i))
    assert not _notices(ctx, "budget")
    ctx.call_model(child, "cloud", "step", prefix="p", tail="8")
    ctx.call_model(root, "cloud", "step", prefix="p", tail="9")
    [told] = _notices(ctx, "budget")
    assert "80%" in told and len(sent) == 1
    assert [n["kind"] for n in retries.recent(ctx, 0)] == ["budget"], "the console reads these"
    sched.cmd_notifications(ctx, SimpleNamespace(all=False, seen=False), Console())


# ---- a corrected run, and a run whose child asks

def _fired(ctx, created):
    [out] = [r for r in sched.tick(ctx, now=created + 65) if r["action"] == "fired"]
    return out["task_id"]


@pytest.mark.parametrize("times", [1, 2])
def test_a_corrected_run_does_not_block_its_schedule(ctx, times):
    base = _base()
    _sched(ctx, created=base)
    tid = _fired(ctx, base)
    for _ in range(times):
        tid = steer(ctx.conn, ctx.log, tid, "only one line").id
    assert "fired" not in _actions(sched.tick(ctx, now=base + 125)), "the correction is the run, and it has not finished"
    ctx.backends["cloud"].queue(FINAL)
    assert [(r["task_id"], r["status"]) for r in sched.run_due(ctx)] == [(tid, "done")]
    assert _actions(sched.tick(ctx, now=base + 185)) == ["fired"]


def test_a_correction_of_a_finished_run_counts_as_the_run_too(ctx):
    base = _base()
    sid = _sched(ctx, created=base)
    tid = _fired(ctx, base)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    steer(ctx.conn, ctx.log, tid, "only one line")
    with pytest.raises(sched.Busy):
        sched.run_now(ctx, sid, now=base + 125)


def test_a_run_a_person_paused_still_blocks_its_schedule(ctx):
    base = _base()
    _sched(ctx, created=base)
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, _fired(ctx, base)), TaskStatus.PAUSED, "human requested")
    assert "fired" not in _actions(sched.tick(ctx, now=base + 125))


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("approve", [True, False])
def test_a_scheduled_run_goes_on_when_the_question_of_its_child_is_answered(ctx, depth, approve):
    base = _base()
    _sched(ctx, created=base)
    top = _fired(ctx, base)
    aid = child_asks(ctx, top, depth)
    assert sched.runnable(ctx.conn) == []
    ctx.resolve_approval(aid, approve)
    assert sched.runnable(ctx.conn) == [top], "the parent goes on, and takes its child with it"


@pytest.mark.parametrize("reply", [FINAL, '<action tool="git_push">{}</action>'], ids=["stops", "asks at the same time"])
def test_a_run_corrected_while_it_works_does_not_block_its_schedule(ctx, reply):
    base = _base()
    _sched(ctx, created=base)
    tid, kids = _fired(ctx, base), []

    def corrected(prefix, tail):
        kids.append(steer(ctx.conn, ctx.log, tid, "only one line").id)
        return reply if reply != FINAL else '<action tool="list_dir">{"path": "work"}</action>'

    ctx.backends["cloud"]._responder = corrected
    [ran] = sched.run_due(ctx)
    assert (ran["task_id"], ran["status"]) == (tid, "paused")
    ctx.backends["cloud"]._responder = lambda prefix, tail: FINAL
    assert run_task(ctx, kids[0]).status == "done"
    assert _actions(sched.tick(ctx, now=base + 125)) == ["fired"]
