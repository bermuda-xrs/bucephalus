from __future__ import annotations

import json
import threading
import time

from agent.control.events import stream_events


def _collect(ctx, task, out):
    for chunk in stream_events(ctx, task.id, live=True, idle_timeout_s=0.2):
        out.append(chunk)


def _names(out):
    return [c.split("event: ", 1)[1].split("\n", 1)[0] for c in out if "event: " in c]


def test_events_written_after_the_replay_still_reach_the_open_stream_and_end_it(ctx, task):
    out: list[str] = []
    t = threading.Thread(target=_collect, args=(ctx, task, out), daemon=True)
    t.start()
    time.sleep(0.5)
    ctx.log.append(task.id, "tool.intent", {"tool": "list_dir", "key": "k", "step": 0, "preview": "p"})
    ctx.log.append(task.id, "task.status_changed", {"status": "done", "reason": ""})
    t.join(10)
    assert not t.is_alive(), "the stream never ended after the task finished"
    assert _names(out) == ["tool.called", "task.status"]
    assert json.loads(out[-1].split("data: ", 1)[1])["status"] == "done"


def test_a_task_that_finished_before_the_stream_opened_does_not_end_a_later_run(ctx, task):
    ctx.log.append(task.id, "task.status_changed", {"status": "done", "reason": ""})
    out: list[str] = []
    t = threading.Thread(target=_collect, args=(ctx, task, out), daemon=True)
    t.start()
    end = time.monotonic() + 20
    while not out and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.6)
    assert out and t.is_alive(), "an old terminal status ended the stream of a run that had not started"
    ctx.log.append(task.id, "task.status_changed", {"status": "running", "reason": ""})
    ctx.log.append(task.id, "task.status_changed", {"status": "failed", "reason": "x"})
    t.join(10)
    assert not t.is_alive()


def _blocks(chunks):
    return [dict(line.split(": ", 1) for line in c.strip().split("\n")) for c in chunks if "event: " in c]


def test_one_stream_follows_many_tasks_and_ends_each_on_its_own(ctx, task):
    from agent import stream
    from agent.control.events import stream_many
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    other = create_task(ctx.conn, ctx.log, TaskContract(goal="other"), Budget(usd=1.0, seconds=60))
    out: list[str] = []
    t = threading.Thread(target=lambda: out.extend(stream_many(ctx, {task.id: -1, other.id: -1}, 0.2)), daemon=True)
    t.start()
    time.sleep(0.5)
    stream.publish(other.id, "token", {"text": "hi"})
    ctx.log.append(task.id, "task.status_changed", {"status": "done", "reason": ""})
    time.sleep(0.6)
    ctx.log.append(task.id, "tool.intent", {"tool": "late", "key": "k", "step": 0, "preview": "p"})
    ctx.log.append(other.id, "task.status_changed", {"status": "failed", "reason": ""})
    t.join(10)
    assert not t.is_alive()
    got = [(b["id"].split(":")[0], b["event"]) for b in _blocks(out)]
    assert sorted(got) == sorted([(other.id, "live.token"), (task.id, "task.status"), (task.id, "stream.end"),
                                  (other.id, "task.status"), (other.id, "stream.end")])


def test_a_stream_opened_again_from_where_it_stopped_misses_and_repeats_nothing(ctx, task):
    from agent.control.events import stream_many

    ctx.log.append(task.id, "tool.intent", {"tool": "seen", "key": "a", "step": 0, "preview": "p"})
    at = ctx.log.last(task.id, "tool.intent")["seq"]
    ctx.log.append(task.id, "tool.receipt", {"key": "a", "ok": True})
    ctx.log.append(task.id, "task.status_changed", {"status": "done", "reason": ""})
    assert [b["event"] for b in _blocks(stream_many(ctx, {task.id: at}, 0.2))] == ["tool.returned", "task.status", "stream.end"]


def test_the_shared_stream_refuses_a_task_that_does_not_exist_and_needs_the_token(ctx, task):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    assert c.get(f"/stream?task={task.id}:-1").status_code == 401
    c.headers["Authorization"] = f"Bearer {app.state.token}"
    assert c.get("/stream?task=t_none:-1").status_code == 404
    assert c.get("/stream").status_code == 422
