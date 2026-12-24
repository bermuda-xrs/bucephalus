from __future__ import annotations

import json
import threading

from fastapi import HTTPException

from ...kernel.asks import owner
from ...kernel.tasks import load_task
from ...kernel.types import TaskStatus

_runs: dict[str, threading.Thread] = {}
_runs_lock = threading.Lock()


def refuse_while_running(what: str) -> None:
    # call it with _runs_lock held, and make the change before letting go: a run starts under the same lock
    if any(t.is_alive() for t in _runs.values()):
        raise HTTPException(409, f"a task is running; {what} when it has finished")


def task_or_404(ctx, task_id: str):
    try:
        return load_task(ctx.conn, task_id)
    except KeyError:
        raise HTTPException(404, "no such task") from None


def to_run(ctx, task_id: str) -> str:
    # a delegated task goes on inside the one that waits for it, never on its own
    top = owner(ctx.conn, task_id)
    parent = load_task(ctx.conn, top).parent_id
    if parent is None or not ctx.log.has(parent, "delegation.opened", match={"child_task_id": top}):
        return top
    item = ctx.log.last(parent, "board.item_taken", "board.item_paused", "board.item_unpaused", match={"child": top})
    waits = item is not None and item["type"] == "board.item_paused"
    return parent if waits or load_task(ctx.conn, parent).status == TaskStatus.RUNNING else top


def find_preset(ctx, name: str, missing: int = 404) -> dict:
    row = ctx.conn.execute("SELECT body_json FROM presets WHERE name=?", (name,)).fetchone()
    if row is None:
        raise HTTPException(missing, f"no preset named {name!r}")
    return json.loads(row[0])
