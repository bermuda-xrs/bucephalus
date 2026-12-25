from __future__ import annotations

import time
from contextlib import contextmanager

from ..kernel.db import transaction
from ..kernel.events import EventLog
from ..kernel.tasks import load_task, set_status
from ..kernel.types import TaskStatus
from .shadow import ShadowRepo, ShadowUnavailable

MODES = ("code", "conversation", "both")


class RewindError(RuntimeError):
    pass


def list_checkpoints(ctx, task_id: str) -> list[dict]:
    return [{**e["payload"], "event": e["seq"], "at": e["created_at"]} for e in ctx.log.events(task_id, "checkpoint.shadow")]


def _choose(cps: list[dict], step: int | None, event: int | None) -> dict:
    if event is not None:
        if (cp := next((c for c in cps if c["event"] == event), None)) is None:
            raise RewindError(f"no checkpoint {event}; have {[c['event'] for c in cps]}")
        return cp
    if step is None:
        return cps[-1]
    found = [c for c in cps if c["step"] == step]
    if not found:
        raise RewindError(f"no checkpoint at step {step}; have {[c['step'] for c in cps]}")
    if len(found) > 1:
        raise RewindError(f"this task ran more than once, so {len(found)} checkpoints are at step {step}: choose one of "
                          f"{', '.join(str(c['event']) for c in found)}. List them with: rewind --list, then use --at NUMBER")
    return found[0]


@contextmanager
def _exclusive(ctx, task_id: str):
    from ..runlock import RunLockBusy, task_lock

    try:
        lock = task_lock(ctx, task_id).acquire()
    except RunLockBusy:
        raise RewindError("the task is still running a step; wait for it to stop, then rewind") from None
    try:
        yield
    finally:
        lock.release()


def _void_approvals(ctx, task_id: str, cp: dict) -> None:
    with transaction(ctx.conn) as w:
        log = EventLog(w)
        kept = {e["payload"]["approval_id"] for e in log.events(task_id, "approval.asked") if e["seq"] < cp["event"]}
        since = {task_id: 0.0}
        for e in log.events(task_id, "delegation.opened"):
            since[e["payload"]["child_task_id"]] = 0.0 if e["seq"] > cp["event"] else cp["at"]
        for tid, at in since.items():
            rows = w.execute("SELECT id, tool FROM approvals WHERE task_id=? AND consumed_at IS NULL "
                             "AND status IN ('pending', 'approved') AND created_at>=?", (tid, at)).fetchall()
            for aid, tool in rows:
                if aid in kept:
                    continue
                w.execute("UPDATE approvals SET status='void', consumed_at=? WHERE id=?", (time.time(), aid))
                log.append(tid, "approval.consumed",
                           {"approval_id": aid, "tool": tool, "decision": "void", "outcome": "void", "why": "rewound"})


def rewind(ctx, task_id: str, step: int | None = None, what: str = "both", event: int | None = None) -> dict:
    if what not in MODES:
        raise RewindError(f"what must be one of {', '.join(MODES)}")
    with _exclusive(ctx, task_id):
        return _rewind(ctx, task_id, step, what, event)


def _rewind(ctx, task_id: str, step: int | None, what: str, event: int | None) -> dict:
    task = load_task(ctx.conn, task_id)
    if task.status == TaskStatus.RUNNING:
        raise RewindError("the task is running; pause it first")
    cps = list_checkpoints(ctx, task_id)
    if not cps:
        raise RewindError("this task has no checkpoints")
    cp = _choose(cps, step, event)

    undo, kept = None, []
    if what in ("code", "both"):
        if not cp.get("sha"):
            raise RewindError("that checkpoint holds no files (the task has no artifact_scope)")
        repo = ShadowRepo.for_task(ctx, task)
        try:
            undo = repo.checkpoint(f"{task_id} before rewind to step {cp['step']}")
            kept = repo.restore(cp["sha"])
        except ShadowUnavailable as e:
            raise RewindError(str(e)) from e
    if what in ("conversation", "both"):
        ctx.log.append(task_id, "task.park_seed",
                       {k: cp[k] for k in ("artifact", "sha256", "entries")})
    _void_approvals(ctx, task_id, cp)
    ctx.log.append(task_id, "task.rewound", {"step": cp["step"], "event": cp["event"], "what": what, "sha": cp.get("sha"),
                                         "undo": undo, "kept": kept})
    set_status(ctx.conn, ctx.log, task, TaskStatus.PAUSED, f"rewound to step {cp['step']} ({what})")
    return {"step": cp["step"], "event": cp["event"], "what": what, "undo": undo, "kept": kept}


def undo(ctx, task_id: str) -> dict:
    with _exclusive(ctx, task_id):
        return _undo(ctx, task_id)


def _undo(ctx, task_id: str) -> dict:
    last = ctx.log.last(task_id, "task.rewound")
    sha = last["payload"].get("undo") if last else None
    if not sha:
        raise RewindError("nothing to undo")
    try:
        kept = ShadowRepo.for_task(ctx, load_task(ctx.conn, task_id)).restore(sha)
    except ShadowUnavailable as e:
        raise RewindError(str(e)) from e
    ctx.log.append(task_id, "task.rewound", {"step": None, "what": "undo", "sha": sha, "undo": None, "kept": kept})
    return {"what": "undo", "sha": sha, "kept": kept}
