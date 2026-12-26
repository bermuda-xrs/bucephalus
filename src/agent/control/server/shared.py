from __future__ import annotations

import json
import threading

from fastapi import HTTPException

from ...cost import BudgetStop
from ...kernel.asks import owner
from ...kernel.tasks import load_task
from ...kernel.types import TaskStatus
from ...models.base import BackendError, Billing, NotLoggedIn, PlanLimit, Retryable
from ...models.stall import ModelStall
from ...shown import clean

_runs: dict[str, threading.Thread] = {}
_runs_lock = threading.Lock()


def refuse_while_running(what: str) -> None:
    # call it with _runs_lock held, and make the change before letting go: a run starts under the same lock
    if any(t.is_alive() for t in _runs.values()):
        raise HTTPException(409, f"a task is running; {what} when it has finished")


SAYS_WHY = {c.__name__ for c in (BackendError, Billing, BudgetStop, ModelStall, NotLoggedIn, PlanLimit, Retryable)}
RESTLESS = {ModelStall.__name__, Retryable.__name__}


def _advised(kind: str, text: str) -> str:
    return (f"{text}. Check the connection to it (for a cloud model, the internet connection), or try again later"
            if kind in RESTLESS else text)


def model_trouble(e: BackendError) -> str:
    return _advised(type(e).__name__, str(e))


def _why(ctx, task_id: str, view: dict) -> str:
    kind = None
    if view["why"] in ("crashed", "model_stalled"):
        kind = {"crashed": "task.crashed", "model_stalled": "task.model_stalled"}[view["why"]]
    elif view["status"] == "pending":
        kind = "task.crashed"  # a plan that could not be drafted; a later plan or refusal takes its place
    row = kind and ctx.log.last(task_id, kind, "plan.drafted", "plan.approved", "plan.rejected")
    if not row or row["type"] != kind:
        return view["why"]
    name, _, text = str(row["payload"].get("error") or "").partition(": ")
    return _advised(name, clean(text)) if name in SAYS_WHY else view["why"]


def with_reason(ctx, task_id: str, view: dict) -> dict:
    return view if view["damaged"] else {**view, "why": _why(ctx, task_id, view)}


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
