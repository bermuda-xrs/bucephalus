from __future__ import annotations


from ..kernel.tasks import load_task
from ..kernel.types import Taint, TaskStatus
from ..ledger.entries import LedgerEntry

MAX_LEN = 4000
OPEN = (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.PAUSED)


class SayError(RuntimeError):
    pass


def say(ctx, task_id: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise SayError("empty message")
    if len(text) > MAX_LEN:
        raise SayError(f"too long ({len(text)} > {MAX_LEN} characters)")
    if load_task(ctx.conn, task_id).status not in OPEN:
        raise SayError("the task has finished; ask again or steer it")
    ctx.log.append(task_id, "human.message", {"text": text})
    return {"task_id": task_id}


def take(ctx, task, step: int) -> list[LedgerEntry]:
    done = max((u for e in ctx.log.events(task.id, "human.message_delivered")
                if (u := e["payload"].get("upto")) is not None), default=-1)
    rows = ctx.log.events(task.id, "human.message", since_seq=done)
    if not rows:
        return []
    ctx.log.append(task.id, "human.message_delivered", {"upto": rows[-1]["seq"], "count": len(rows), "step": step})
    tracker = ctx.taint_tracker(task.id)
    out = []
    for row in rows:
        text = row["payload"]["text"]
        tracker.observe(text, Taint.USER)
        tracker.own(text)
        e = LedgerEntry.observation("The user says, while you work: " + text, taint=Taint.USER, label="user-message")
        e.pinned = True
        out.append(e)
    return out
