from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from agent.control import events as control_events
from agent.control.server import create_app
from agent.control.server.shared import _runs
from agent.kernel.removal import remove_tasks
from agent.kernel.tasks import create_task, load_task, pause, set_status, steer
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.runlock import task_lock

ENDED = [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.HALTED]


@pytest.fixture
def api(ctx, workspace):
    app = create_app(ctx)
    return TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})


def _status(ctx, task):
    return load_task(ctx.conn, task.id).status


@pytest.mark.parametrize("background", ["true", "false"])
def test_a_task_that_runs_in_another_program_is_busy_not_failed(ctx, task, api, background):
    before = ctx.log.count(task.id)
    with task_lock(ctx, task.id):
        r = api.post(f"/tasks/{task.id}/run?background={background}")
        if task.id in _runs:
            _runs[task.id].join(30)
    assert r.status_code == 409 and "already running" in r.json()["detail"], r.text
    assert ctx.log.count(task.id) == before, [e["type"] for e in ctx.log.events(task.id)]


def test_a_task_taken_by_another_program_just_after_the_check_gets_no_false_failure(ctx, task, api, monkeypatch):
    from agent.control.server import tasks as routes
    from agent.runlock import RunLockBusy

    def taken(*a, **k):
        raise RunLockBusy("held")

    monkeypatch.setattr(routes, "run_task", taken)
    assert api.post(f"/tasks/{task.id}/run").status_code == 200
    _runs[task.id].join(30)
    assert not ctx.log.has(task.id, "task.status_changed", match={"status": "failed"})


def test_pause_before_the_start_says_so_and_changes_nothing(ctx, task, api):
    r = api.post(f"/tasks/{task.id}/pause")
    assert r.status_code == 409 and "not started" in r.json()["detail"]
    assert _status(ctx, task) == TaskStatus.PENDING


@pytest.mark.parametrize("ended", ENDED)
def test_pause_after_the_end_leaves_the_task_as_it_ended(ctx, task, api, ended):
    set_status(ctx.conn, ctx.log, task, ended)
    r = api.post(f"/tasks/{task.id}/pause")
    assert r.status_code == 409 and "finished" in r.json()["detail"]
    assert _status(ctx, task) == ended


def test_pause_that_meets_the_end_of_the_run_does_not_undo_it(ctx, task):
    set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)
    seen_running = load_task(ctx.conn, task.id)
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    assert seen_running.status == TaskStatus.RUNNING
    assert pause(ctx.conn, task.id) == TaskStatus.DONE
    assert _status(ctx, task) == TaskStatus.DONE


def test_pausing_twice_is_one_pause(ctx, task, api):
    set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)
    assert [api.post(f"/tasks/{task.id}/pause").status_code for _ in range(2)] == [200, 200]
    assert _status(ctx, task) == TaskStatus.PAUSED
    assert len([e for e in ctx.log.events(task.id, "task.status_changed") if e["payload"]["status"] == "paused"]) == 1


@pytest.mark.parametrize("ended", ENDED)
def test_a_comment_on_a_finished_task_leaves_it_finished_and_deletable(ctx, task, ended):
    set_status(ctx.conn, ctx.log, task, ended)
    child = steer(ctx.conn, ctx.log, task.id, "shorter")
    assert _status(ctx, task) == ended
    set_status(ctx.conn, ctx.log, child, TaskStatus.DONE)
    assert task.id in remove_tasks(ctx, [task.id])["removed"]


def test_a_comment_on_a_paused_task_still_replaces_it(ctx, task):
    set_status(ctx.conn, ctx.log, task, TaskStatus.PAUSED, "approval")
    steer(ctx.conn, ctx.log, task.id, "shorter")
    assert ctx.log.last(task.id, "task.status_changed")["payload"]["reason"] == "superseded by steer"


def _watch(ctx, ids, since=-1):
    out = []
    t = threading.Thread(target=lambda: out.extend(control_events.stream_many(ctx, {i: since for i in ids}, 0.2)), daemon=True)
    t.start()
    return t, out


@pytest.mark.parametrize("ended", ENDED)
def test_watching_a_finished_task_ends(ctx, task, monkeypatch, ended):
    monkeypatch.setattr(control_events, "END_CHECK_S", 0.3, raising=False)
    set_status(ctx.conn, ctx.log, task, ended)
    for since in (-1, 10**6):
        t, out = _watch(ctx, [task.id], since)
        t.join(20)
        assert not t.is_alive(), "the stream of a finished task stays open"
        assert "stream.end" in out[-1]


def test_a_finished_task_ends_while_another_is_still_watched(ctx, task, monkeypatch):
    monkeypatch.setattr(control_events, "END_CHECK_S", 0.3, raising=False)
    other = create_task(ctx.conn, ctx.log, TaskContract(goal="other"), Budget(usd=1, seconds=60))
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    t, out = _watch(ctx, [task.id, other.id])
    deadline = time.monotonic() + 20
    while not any("stream.end" in c for c in out) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [c.split("id: ")[1].split(":")[0] for c in out if "stream.end" in c] == [task.id] and t.is_alive()
    set_status(ctx.conn, ctx.log, other, TaskStatus.DONE)
    t.join(20)
    assert not t.is_alive()


def test_a_failed_task_that_is_about_to_run_again_stays_watched(ctx, task, monkeypatch):
    monkeypatch.setattr(control_events, "END_CHECK_S", 0.2, raising=False)
    set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED)

    class Starting:
        def is_alive(self):
            return True

    monkeypatch.setitem(_runs, task.id, Starting())
    t, out = _watch(ctx, [task.id])
    time.sleep(1)
    assert t.is_alive()
    monkeypatch.delitem(_runs, task.id)
    t.join(20)
    assert not t.is_alive()


@pytest.mark.parametrize("change", ["select", "preset"])
def test_a_model_is_not_switched_while_a_run_starts(ctx, task, api, monkeypatch, change):
    from agent.control.server import tasks as routes
    from agent.models import local

    ctx.backends["cloud"].cfg.model_server = "ollama"
    ctx.backends["cloud"].cfg.endpoint = "http://127.0.0.1:1"
    monkeypatch.setattr(local, "server_of", lambda cfg: "here")
    monkeypatch.setattr(local, "guard", lambda *a: "here")
    monkeypatch.setattr(local, "installed", lambda e: ["other"])
    api.put("/presets/p", json={"executor_model": "other", "accept_same_model": True})
    running, finish, models, answers = threading.Event(), threading.Event(), [], []

    def run(c, tid):
        models.append(c.backends["cloud"].cfg.model)
        running.set()
        finish.wait(30)
        models.append(c.backends["cloud"].cfg.model)

    monkeypatch.setattr(routes, "run_task", run)
    cfg = ctx.backends["cloud"].cfg
    entered = threading.Event()

    class Cfg(type(cfg)):
        def __setattr__(self, name, value):
            if name == "model" and not entered.is_set():
                entered.set()
                running.wait(2)  # the run would start here, after the check that nothing runs
            super().__setattr__(name, value)

    object.__setattr__(cfg, "__class__", Cfg)
    path, body = ("/models/select", {"model": "other"}) if change == "select" else ("/presets/p/apply", None)
    switch = threading.Thread(target=lambda: answers.append(api.post(path, json=body).status_code))
    switch.start()
    assert entered.wait(20)
    assert api.post(f"/tasks/{task.id}/run").status_code == 200
    assert running.wait(20)
    switch.join(20)
    finish.set()
    _runs[task.id].join(20)
    assert answers == [200] and models == ["other", "other"], "the model changed under a run that had started"
