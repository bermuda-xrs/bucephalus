from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from ..kernel.db import chain_lock, transaction
from ..kernel.events import EventLog
from ..kernel.integrity import IntegrityError

MAX_RETURNS = 1
_PIN = "board.spec_pinned"
_MOVES = ("board.item_taken", "board.item_renewed", "board.item_returned", "board.item_done", "board.item_blocked")


class LeaseLost(RuntimeError):
    ...


def now() -> float:
    return time.time()


@dataclass
class Item:
    id: str
    title: str
    check: str
    status: str = "todo"
    child: str | None = None
    returns: int = 0
    note: str = ""
    worker: str = ""
    until: float = 0.0


def run_dir(ctx, task_id: str) -> Path:
    return ctx.config.resolve_state("runs") / task_id


def _write(p: Path, text: str) -> None:
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def _progress(items: list[Item]) -> str:
    def part(title, states):
        rows = [f"- {i.id}: {i.title}" + (f" ({i.note})" if i.note else "") for i in items if i.status in states]
        return f"## {title}\n" + ("\n".join(rows) or "- none") + "\n"
    return "# Progress\n\n" + part("Done", ("done",)) + "\n" + part("Next", ("doing", "todo")) + "\n" + part("Blocked", ("blocked",))


def _render(ctx, task_id: str, items: list[Item]) -> None:
    d = run_dir(ctx, task_id)
    rows = [{k: v for k, v in asdict(i).items() if v and k not in ("check", "worker", "until")} for i in items]
    _write(d / "features.json", json.dumps(rows, indent=2))
    _write(d / "progress.md", _progress(items))


def items(conn, task_id: str, plan) -> list[Item]:
    return _replay(conn, task_id, {s.id: Item(s.id, s.intent, s.success_criterion) for s in plan.steps})


def _replay(conn, task_id: str, state: dict[str, Item]) -> list[Item]:
    marks = ",".join("?" * len(_MOVES))
    for etype, raw in conn.execute(f"SELECT type, payload_json FROM events WHERE task_id=? AND type IN ({marks}) "
                                   "ORDER BY seq", (task_id, *_MOVES)):
        p = json.loads(raw)
        i = state.setdefault(p["item"], Item(p["item"], "", ""))
        if etype == "board.item_taken":
            i.status, i.child = "doing", p["child"]
            i.worker, i.until = p.get("worker", "main"), p.get("until", 0.0)
        elif etype == "board.item_renewed":
            if p["child"] == i.child:
                i.until = p["until"]
        elif etype == "board.item_returned":
            i.status, i.child, i.returns, i.note = "todo", None, i.returns + 1, p["reasons"]
        else:
            i.status = "done" if etype == "board.item_done" else "blocked"
            i.note = p.get("note", "")
    return list(state.values())


def _lease(ctx) -> float:
    return now() + ctx.config.limits.board_lease_seconds


def claim(ctx, task_id: str, plan, worker: str = "main") -> Item | None:
    from ..kernel.tasks import new_task_id

    with chain_lock(), transaction(ctx.conn) as w:
        its = items(w, task_id, plan)
        free = next((i for i in its if i.status == "todo"), None) or next(
            (i for i in its if i.status == "doing" and i.until <= now()), None)
        if free is not None:
            free.status, free.child, free.worker, free.until = "doing", new_task_id(), worker, _lease(ctx)
            log = EventLog(w)
            log.append(task_id, "board.item_taken", {"item": free.id, "child": free.child, "worker": worker, "until": free.until})
    return free


def _resume(ctx, task_id: str, plan, worker: str) -> list[Item]:
    with chain_lock(), transaction(ctx.conn) as w:
        mine = [i for i in items(w, task_id, plan) if i.status == "doing" and i.worker == worker]
        log = EventLog(w)
        for i in mine:
            i.until = _lease(ctx)
            log.append(task_id, "board.item_renewed", {"item": i.id, "child": i.child, "until": i.until})
    return mine


def _held(its: list[Item], child_id: str) -> Item | None:
    return next((i for i in its if i.status == "doing" and i.child == child_id), None)


def keep_lease(ctx, child) -> None:
    if child.parent_id is None or ctx.conn.execute(
            "SELECT 1 FROM events WHERE task_id=? AND type='board.item_taken' "
            "AND json_extract(payload_json, '$.child')=? LIMIT 1", (child.parent_id, child.id)).fetchone() is None:
        return
    with chain_lock(), transaction(ctx.conn) as w:
        item = _held(_replay(w, child.parent_id, {}), child.id)
        if item is None:
            raise LeaseLost(f"another worker took over the board item of {child.id}")
        if item.until - now() < ctx.config.limits.board_lease_seconds / 2:
            log = EventLog(w)
            log.append(child.parent_id, "board.item_renewed", {"item": item.id, "child": child.id, "until": _lease(ctx)})


def _settle(ctx, task_id: str, plan, item: Item, outcome: str, payload: dict) -> None:
    with chain_lock(), transaction(ctx.conn) as w:
        if _held(items(w, task_id, plan), item.child) is not None:
            log = EventLog(w)
            log.append(task_id, {"done": "board.item_done", "blocked": "board.item_blocked",
                                 "returned": "board.item_returned"}[outcome],
                       {"item": item.id, "child": item.child, **payload})


def _shown(ctx, task_id: str, plan) -> list[Item]:
    its = items(ctx.conn, task_id, plan)
    _render(ctx, task_id, its)
    return its


def write_board(ctx, task, plan) -> Path:
    d = run_dir(ctx, task.id)
    d.mkdir(parents=True, exist_ok=True)
    checks = "\n".join(f"- {s.id}: {s.success_criterion} — {s.intent}" for s in plan.steps)
    _write(d / "spec.md", f"# {plan.objective}\n\n## Done checks\n{checks}\n")
    _render(ctx, task.id, [Item(s.id, s.intent, s.success_criterion) for s in plan.steps])
    ctx.log.append(task.id, "board.written", {"run": str(d), "items": len(plan.steps)})
    return d


def _spec_hash(d: Path) -> str:
    return hashlib.sha256((d / "spec.md").read_bytes()).hexdigest()


def pin_spec(ctx, task) -> None:
    d = run_dir(ctx, task.id)
    if (d / "spec.md").is_file():
        ctx.log.append(task.id, "board.spec_pinned", {"hash": _spec_hash(d)})


def _pinned(ctx, task_id: str) -> str | None:
    row = ctx.conn.execute("SELECT json_extract(payload_json, '$.hash') FROM events WHERE task_id=? AND type=? "
                           "ORDER BY seq DESC LIMIT 1", (task_id, _PIN)).fetchone()
    return row[0] if row else None


def is_board(ctx, task_id: str) -> bool:
    return _pinned(ctx, task_id) is not None


def verify_spec_pin(ctx, task) -> str | None:
    d = run_dir(ctx, task.id)
    pinned, present = _pinned(ctx, task.id), (d / "spec.md").is_file()
    if pinned is None and not present:
        return None
    if pinned is None:
        raise IntegrityError("spec.md was never approved; approve the plan again")
    if not present:
        raise IntegrityError(f"spec.md is gone from {d}")
    if _spec_hash(d) != pinned:
        raise IntegrityError("spec.md was edited after approval; approve the plan again")
    return (d / "spec.md").read_text(encoding="utf-8")


def _judged_out(ctx, child_id: str) -> str | None:
    row = ctx.conn.execute("SELECT type, payload_json FROM events WHERE task_id=? AND type IN "
                           "('verify.passed', 'verify.failed') ORDER BY seq DESC LIMIT 1", (child_id,)).fetchone()
    p = json.loads(row[1]) if row and row[0] == "verify.failed" else {}
    if p.get("verifier") != "judge":
        return None
    return ("the judge failed it (reasons held out under measurement)"
            if getattr(ctx.config, "grader_held_out", False) else str(p.get("detail", ""))[:500])


def _work(ctx, child_id: str):
    from ..execute.loop import run_task

    return run_task(ctx, child_id)


def _child(ctx, task, item: Item, spec: str):
    from ..kernel.tasks import create_task, load_task
    from ..kernel.types import Budget, TaskContract

    try:
        return load_task(ctx.conn, item.child)
    except KeyError:
        pass
    goal = (f"{spec}\nWork only this item of the run board, then give your final answer.\n"
            f"Item {item.id}: {item.title}\nIts done check: {item.check}")
    budget = Budget(usd=task.budget.usd, seconds=int(task.budget.remaining_seconds()))
    return create_task(ctx.conn, ctx.log, TaskContract(goal=goal, success_criterion=item.check,
                                                       artifact_scope=task.contract.artifact_scope),
                       budget, parent_id=task.id, task_id=item.child)


# ponytail: one fresh child session per item; a session spanning N items (to share the prompt cache) is the upgrade
def run_board(ctx, task_id: str, worker: str = "main"):
    from ..execute.loop import TaskResult, open_run
    from ..kernel.tasks import load_task, set_status, spend
    from ..kernel.types import TaskStatus
    from .planner import verify_plan_pin

    task = load_task(ctx.conn, task_id)
    open_run(ctx, task)
    n = 0
    try:
        plan = verify_plan_pin(ctx, task)
        orphans = _resume(ctx, task.id, plan, worker)
        while True:
            spec = verify_spec_pin(ctx, task)
            its = items(ctx.conn, task.id, plan)
            if not any(i.status in ("todo", "doing") for i in its):
                break
            if task.budget.exhausted():
                set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "budget_exhausted")
                return TaskResult(task.id, "budget_exhausted", _progress(its), n)
            item = orphans.pop(0) if orphans else claim(ctx, task.id, plan, worker)
            if item is None:
                return TaskResult(task.id, "running", _progress(its), n, "other workers hold the rest of the board")
            _shown(ctx, task.id, plan)
            child = _child(ctx, task, item, spec)
            if child.status not in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.HALTED):
                before = child.budget
                r = _work(ctx, child.id)
                child = load_task(ctx.conn, child.id)
                spend(ctx.conn, ctx.log, task, usd=child.budget.spent_usd - before.spent_usd,
                      seconds=child.budget.spent_seconds - before.spent_seconds)
                if r.status == "lease_lost":
                    continue
                if r.status == "paused":
                    set_status(ctx.conn, ctx.log, task, TaskStatus.PAUSED, r.reason)
                    return TaskResult(task.id, "paused", None, n, r.reason, r.approval_id)
            ok = child.status == TaskStatus.DONE
            why = None if ok else _judged_out(ctx, child.id)
            n += 1
            if why and item.returns < MAX_RETURNS:
                _settle(ctx, task.id, plan, item, "returned", {"reasons": why})
            elif ok:
                _settle(ctx, task.id, plan, item, "done", {})
            else:
                _settle(ctx, task.id, plan, item, "blocked",
                        {"note": why or f"task {child.id} {child.status.value}"})
            _shown(ctx, task.id, plan)
    except IntegrityError:
        set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "integrity_halt")
        raise
    blocked = any(i.status == "blocked" for i in its)
    set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED if blocked else TaskStatus.DONE,
               "blocked items" if blocked else "")
    return TaskResult(task.id, "failed" if blocked else "done", _progress(its), n)


def unfinished(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT t.id FROM tasks t JOIN events e ON e.task_id = t.id "
        "WHERE e.type=? AND t.status='running' ORDER BY t.created_at", (_PIN,))]
