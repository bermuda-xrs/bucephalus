from __future__ import annotations

import threading

import pytest

from agent import stream as bus
from agent.control.events import stream_events, stream_many
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract


def test_the_stream_replays_then_delivers_live_output_in_order(ctx):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]),
                    Budget(usd=1.0, seconds=60))
    ctx.log.append(t.id, "tool.intent", {"tool": "read_file", "step": 0, "key": "k", "preview": "p"})
    gen = stream_events(ctx, t.id, live=True, idle_timeout_s=0.2)
    replayed = next(gen)
    assert "event: tool.called" in replayed
    rest = next(gen)
    assert rest.startswith(":")
    bus.publish(t.id, "waiting", {"step": 0, "backend": "cloud"})
    bus.publish(t.id, "token", {"text": "hello"})
    a, b = next(gen), next(gen)
    assert "event: live.waiting" in a
    assert "event: live.token" in b and '"hello"' in b
    assert "id: " in replayed and "id: " not in a + b, "a program connects again from the last recorded event"
    gen.close()


def test_the_monitor_never_rides_the_stream(ctx):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]),
                    Budget(usd=1.0, seconds=60))
    out = "".join(stream_events(ctx, t.id))
    assert "monitor" not in out


@pytest.mark.parametrize("stream", [lambda ctx, tid: stream_events(ctx, tid, live=True), lambda ctx, tid: stream_many(ctx, {tid: -1})],
                         ids=["one task", "many tasks"])
def test_a_quiet_stream_gives_the_server_a_chance_to_stop(ctx, stream):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1.0, seconds=60))
    got, gen = [], stream(ctx, t.id)
    reader = threading.Thread(target=lambda: got.extend(next(gen) for _ in range(3)), daemon=True)
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "the server cannot stop while it waits for the next part"
    assert not any("event:" in part for part in got)
