from __future__ import annotations

import json
from typing import Iterator

from ..kernel.integrity import IntegrityError

CLIENT_EVENTS = {
    "plan.drafted": "plan.drafted",
    "plan.approved": "plan.approved",
    "tool.intent": "tool.called",
    "tool.receipt": "tool.returned",
    "review.requested": "review.requested",
    "review.decided": "review.decided",
    "delegation.opened": "delegation.opened",
    "task.budget_spent": "budget.updated",
    "task.status_changed": "task.status",
    "deviation.detected": "deviation.detected",
    "integrity.halt": "alert.integrity",
    "model.window_short": "alert.window",
}

FORBIDDEN_PREFIXES = ("monitor.",)

ALERT_EVENTS = {"alert.integrity"}
OPEN_STATUSES = ("pending", "running", "paused")
POLL_S = 0.25
END_CHECK_S = 2.0


def to_client_event(internal: dict) -> dict | None:
    name = CLIENT_EVENTS.get(internal["type"])
    if name is None:
        return None
    if any(name.startswith(p) for p in FORBIDDEN_PREFIXES):
        raise AssertionError(f"attempted to emit {name} on the client channel")
    return {"event": name, "seq": internal["seq"], "data": internal["payload"]}


def sse(event: dict) -> str:
    number = "" if event["seq"] is None else f"id: {event['seq']}\n"
    return f"{number}event: {event['event']}\ndata: {json.dumps(event['data'])}\n\n"


KEEPALIVE = ": keepalive\n\n"


def _finished(ctx, task_ids) -> set[str]:
    from .server.shared import _runs

    rows = dict(ctx.conn.execute(f"SELECT id, status FROM tasks WHERE id IN ({','.join('?' * len(task_ids))})", list(task_ids)))
    return {t for t in task_ids if rows.get(t) not in OPEN_STATUSES and not (t in _runs and _runs[t].is_alive())}


def _follow(ctx, since: dict[str, int], live: bool, idle_timeout_s: float) -> Iterator[tuple[str, dict | None]]:
    # yields (task, event), (task, None) when that task ended, ("", None) when all were quiet for a while,
    # and ("", {}) every round, since a server that closes waits until this gives something back
    import queue
    import time

    from .. import stream as bus

    last, ended = dict(since), set()

    def news(tid: str, replay: bool = False) -> Iterator[tuple[str, dict]]:
        try:
            found = ctx.log.events(tid, since_seq=last[tid])
        except IntegrityError as e:
            ended.add(tid)
            yield tid, {"event": "task.damaged", "seq": None, "data": {"detail": str(e)}}
            return
        for e in found:
            last[tid] = e["seq"]
            ce = to_client_event(e)
            if ce and ce["event"] not in ALERT_EVENTS:
                yield tid, ce
                if not replay and ce["event"] == "task.status" and ce["data"].get("status") not in OPEN_STATUSES:
                    ended.add(tid)

    for tid in since:
        yield from news(tid, replay=since[tid] < 0)  # an old end says nothing about a run about to start
    if not live:
        return

    q: "queue.Queue[tuple[str, str, dict]]" = queue.Queue()
    stops = [bus.subscribe(tid, lambda kind, data, tid=tid: q.put((tid, kind, data))) for tid in since]
    try:
        quiet_since = time.monotonic()
        finished, check_at = set(), quiet_since + END_CHECK_S
        while True:
            if time.monotonic() >= check_at:
                # twice in a row: a finished task whose next run is about to start is not finished the second time
                was, finished = finished, _finished(ctx, last)
                ended |= was & finished
                check_at = time.monotonic() + END_CHECK_S
            for tid in list(last):
                if tid not in ended:
                    yield from news(tid)
                if tid in ended:
                    del last[tid]
                    yield tid, None
            if not last:
                return
            sweep_at = time.monotonic() + POLL_S
            while (left := sweep_at - time.monotonic()) > 0:
                try:
                    tid, kind, data = q.get(timeout=min(idle_timeout_s, left))
                except queue.Empty:
                    break
                quiet_since = time.monotonic()
                if tid not in last or tid in ended:
                    continue
                yield from news(tid)
                if tid in ended:
                    continue
                yield tid, {"event": f"live.{kind}", "seq": None, "data": data}  # not in the record, so there is no number to go on from
            if time.monotonic() - quiet_since >= idle_timeout_s:
                quiet_since = time.monotonic()
                yield "", None
            else:
                yield "", {}
    finally:
        for stop in stops:
            stop()


def stream_events(ctx, task_id: str, since_seq: int = -1,
                  live: bool = False, idle_timeout_s: float = 30.0) -> Iterator[str]:
    for tid, event in _follow(ctx, {task_id: since_seq}, live, idle_timeout_s):
        if event:
            yield sse(event)
        elif not tid:
            yield KEEPALIVE if event is None else ""


def stream_many(ctx, since: dict[str, int], idle_timeout_s: float = 30.0) -> Iterator[str]:
    seen = dict(since)
    for tid, event in _follow(ctx, since, True, idle_timeout_s):
        if not tid:
            yield KEEPALIVE if event is None else ""
            continue
        event = event or {"event": "stream.end", "seq": "end", "data": {}}
        if event["seq"] is not None:
            seen[tid] = event["seq"]
        yield sse({**event, "seq": f"{tid}:{seen[tid]}"})
