from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from .kernel.types import Taint, TaskStatus
from .shown import clean
from .ledger.entries import LedgerEntry

WHY = {
    "budget_exhausted": "it ran out of budget",
    "max_steps": "it used all its steps without an accepted answer",
    "plateau": "its answers stopped getting better",
    "model_stalled": "the model stopped responding",
    "stuck": "it kept repeating the same failing action",
    "lease_lost": "another worker took it over",
    "integrity_halt": "its record did not verify",
}
DIED = "the program stopped before the task ended"
MAX_LISTED = 20
MAX_WAIT_S = 60.0


@dataclass(frozen=True)
class Retry:
    n: int
    limit: int
    why: str
    error: str = ""


def _limit(ctx) -> int:
    return ctx.config.limits.max_retries


def notice(ctx, task_id: str | None, kind: str, detail: dict) -> None:
    from .channel.telegram import send_to_allowed
    from .github.notify import insert, plain
    from .stream import publish

    detail = {**detail, "text": plain(detail["text"], 600)}
    insert(ctx, "n_" + uuid.uuid4().hex[:12], kind, detail, time.time(), task_id)
    if task_id:
        publish(task_id, "notice", {"text": detail["text"]})
    who = {"telegram": "Telegram", "schedule": "Schedules"}.get(kind.split(".")[0], "GitHub")
    send_to_allowed(ctx, f"{task_id or who}: {detail['text']}")


def tell(ctx, task_id: str, what: str, n: int, why: str, stopped: bool = False) -> str:
    from .github.notify import plain

    limit = _limit(ctx)
    spent = f"All {limit} retries are used; raise" if limit else "Retries are off; set"
    text = (f"{what} was not tried again: {plain(why)}. {spent} limits.max_retries to allow more"
            if stopped else f"{what} is being tried again, retry {n} of {limit}: {plain(why)}")
    detail = {"what": what, "retry": n, "max": limit, "why": plain(why), "stopped": stopped, "text": text}
    ctx.log.append(task_id, "retry.stopped" if stopped else "retry.started", detail)
    notice(ctx, task_id, "retry", detail)
    return text


def shown(ctx, task_id: str) -> list[str]:
    return [e["payload"]["text"] for e in ctx.log.events(task_id, "retry.started", "retry.stopped")]


def why_ended(ctx, task) -> str:
    last = ctx.log.last(task.id, "task.status_changed") if task.status in (TaskStatus.FAILED, TaskStatus.HALTED) else None
    return clean(last["payload"].get("reason") or "") if last else ""


def recent(ctx, since: float) -> list[dict]:
    return [{"id": r[0], "task_id": r[1], "text": r[2], "kind": r[3]} for r in ctx.conn.execute(
        "SELECT id, task_id, json_extract(detail_json, '$.text'), kind FROM notifications WHERE kind IN ('retry', 'price', 'approval', 'budget', "
        "'schedule', 'github.trouble', 'telegram.trouble', 'web.wait', 'mcp.trouble', 'skill.trouble') AND created_at>=? ORDER BY created_at, rowid", (since,)).fetchall()]


def failed_before(ctx, task, board: bool = False) -> Retry | None:
    if task.status == TaskStatus.RUNNING and not board:
        why, error = DIED, ""
    elif task.status in (TaskStatus.FAILED, TaskStatus.HALTED):
        last = ctx.log.last(task.id, "task.status_changed")
        reason = str(last["payload"].get("reason") or "") if last else ""
        crash = ctx.log.last(task.id, "task.crashed") if reason == "crashed" else None
        error = str(crash["payload"].get("error") or "") if crash else ""
        why = "it crashed" if crash else WHY.get(reason, reason or "it failed")
    else:
        return None
    n = sum(e["payload"]["what"] == "The task" for e in ctx.log.events(task.id, "retry.started")) + 1
    return Retry(n, _limit(ctx), why, error)


def begin(ctx, task, retry: Retry) -> bool:
    from .kernel.tasks import set_status

    why = f"{retry.why}: {retry.error}" if retry.error else retry.why
    if retry.n > retry.limit:
        if task.status == TaskStatus.RUNNING:
            set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "retry_limit")
        tell(ctx, task.id, "The task", retry.n, why, stopped=True)
        return False
    tell(ctx, task.id, "The task", retry.n, why)
    return True


def refuse(ctx, task, retry: Retry, why: str) -> str:
    text = (f"The task was not tried again, because no blocked item can go on ({clean(why)[:300]}). Raise limits.max_retries, "
            f"or make a new plan with: bucephalus plan {task.id} --board")
    detail = {"what": "The task", "retry": retry.n, "max": retry.limit, "why": why, "stopped": True, "text": text}
    ctx.log.append(task.id, "retry.stopped", detail)
    notice(ctx, task.id, "retry", detail)
    return text


def _done_before(ctx, task_id: str) -> list[str]:
    rewound = ctx.log.last(task_id, "task.rewound")
    intents, out = {}, []
    for e in ctx.log.events(task_id, "tool.intent", "tool.receipt", since_seq=rewound["seq"] if rewound else -1):
        p = e["payload"]
        if e["type"] == "tool.intent":
            intents[p.get("key")] = p
        elif p.get("ok") and (tool := ctx.tools.get(p["tool"])) is not None and tool.side_effecting:
            out.append(str(intents.get(p.get("key"), p).get("preview") or p["tool"])[:160])
    return out


def entries(ctx, task, retry: Retry) -> list[LedgerEntry]:
    out = [LedgerEntry.note(
        f"The harness started this task again (retry {retry.n} of {retry.limit}) because the last run failed: {retry.why}. "
        "Take that failure into account: do not repeat what caused it, and check what is already done before you repeat "
        "an action.", pinned=True)]
    if retry.error:
        ctx.taint_tracker(task.id).observe(retry.error, Taint.UNTRUSTED)
        out.append(LedgerEntry.observation(f"The error that ended the last run: {retry.error[:500]}", label="last_failure"))
    if done := _done_before(ctx, task.id):
        more = f"\n  (and {len(done) - MAX_LISTED} earlier)" if len(done) > MAX_LISTED else ""
        out.append(LedgerEntry.observation(
            "Actions that already succeeded in earlier runs of this task:\n" + "\n".join(f"  {x}" for x in done[-MAX_LISTED:]) + more,
            taint=Taint.USER, label="earlier_actions"))
    return out


def model_note(n: int, limit: int, why: str) -> str:
    return (f"\n\nNote from the harness: the last attempt at this request failed before an answer arrived ({why}). "
            f"This is retry {n} of {limit}. Answer the request above.")


def wait_s(n: int, after: float) -> float:
    return min(max(2.0 ** n, after), MAX_WAIT_S)
