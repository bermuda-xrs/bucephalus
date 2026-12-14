from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from ..kernel.integrity import IntegrityError

STATUSES = ("todo", "doing", "done", "blocked")
MAX_RETURNS = 1
_PIN = "board.spec_pinned"


class BoardError(ValueError):
    pass


def run_dir(ctx, task_id: str) -> Path:
    return ctx.config.resolve_state("runs") / task_id


def _write(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def _progress(items: list[dict]) -> str:
    def part(title, states):
        rows = [f"- {i['id']}: {i['title']}" + (f" ({i['note']})" if i.get("note") else "")
                for i in items if i["status"] in states]
        return f"## {title}\n" + ("\n".join(rows) or "- none") + "\n"
    return "# Progress\n\n" + part("Done", ("done",)) + "\n" + part("Next", ("doing", "todo")) + "\n" + part("Blocked", ("blocked",))


def _save(d: Path, items: list[dict]) -> None:
    _write(d / "features.json", json.dumps(items, indent=2))
    _write(d / "progress.md", _progress(items))


def write_board(ctx, task, plan) -> Path:
    d = run_dir(ctx, task.id)
    d.mkdir(parents=True, exist_ok=True)
    checks = "\n".join(f"- {s.id}: {s.success_criterion} — {s.intent}" for s in plan.steps)
    _write(d / "spec.md", f"# {plan.objective}\n\n## Done checks\n{checks}\n")
    _save(d, [{"id": s.id, "title": s.intent, "status": "todo"} for s in plan.steps])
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


def read_features(d: Path, spec: str) -> list[dict]:
    try:
        items = json.loads((d / "features.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BoardError(f"features.json is unreadable: {e}") from e
    if not isinstance(items, list):
        raise BoardError("features.json must be a list of items")
    known, seen = set(re.findall(r"^- (\S+): ", spec, re.M)), set()
    for i in items:
        ok = (isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("title"), str)
              and i.get("status") in STATUSES and (i["status"] != "doing" or isinstance(i.get("child"), str)))
        if not ok:
            raise BoardError(f"features.json has a malformed item: {str(i)[:120]}")
        if i["id"] in seen or i["id"] not in known:
            raise BoardError(f"features.json item {i['id']!r} is repeated or not in the approved spec")
        seen.add(i["id"])
    return items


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


def _child(ctx, task, item: dict, spec: str):
    from ..kernel.tasks import create_task, load_task
    from ..kernel.types import Budget, TaskContract

    try:
        return load_task(ctx.conn, item["child"])
    except KeyError:
        pass
    check = re.search(rf"^- {re.escape(item['id'])}: (\S+)", spec, re.M).group(1)
    goal = (f"{spec}\nWork only this item of the run board, then give your final answer.\n"
            f"Item {item['id']}: {item['title']}\nIts done check: {check}")
    budget = Budget(usd=task.budget.remaining_usd(), seconds=int(task.budget.remaining_seconds()))
    return create_task(ctx.conn, ctx.log, TaskContract(goal=goal, success_criterion=check,
                                                       artifact_scope=task.contract.artifact_scope),
                       budget, parent_id=task.id, task_id=item["child"])


# ponytail: one fresh child session per item; a session spanning N items (to share the prompt cache) is the upgrade
def run_board(ctx, task_id: str):
    from ..execute.loop import TaskResult
    from ..kernel.integrity import resume
    from ..kernel.tasks import load_task, new_task_id, set_status, spend
    from ..kernel.types import TaskStatus
    from .planner import verify_plan_pin

    task = load_task(ctx.conn, task_id)
    d, n = run_dir(ctx, task.id), 0
    try:
        resume(ctx.conn, task.id, ctx.log, ctx.anchor)
        verify_plan_pin(ctx, task)
        set_status(ctx.conn, ctx.log, task, TaskStatus.RUNNING)
        while True:
            spec = verify_spec_pin(ctx, task)
            items = read_features(d, spec)
            item = (next((i for i in items if i["status"] == "doing"), None)
                    or next((i for i in items if i["status"] == "todo"), None))
            if item is None:
                break
            if task.budget.exhausted():
                set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "budget_exhausted")
                return TaskResult(task.id, "budget_exhausted", _progress(items), n)
            if item["status"] == "todo":
                item.update(status="doing", child=new_task_id())
                _save(d, items)
                ctx.log.append(task.id, "board.item_taken", {"item": item["id"], "child": item["child"]})
            child = _child(ctx, task, item, spec)
            if child.status not in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.HALTED):
                before = child.budget
                r = _work(ctx, child.id)
                child = load_task(ctx.conn, child.id)
                spend(ctx.conn, ctx.log, task, usd=child.budget.spent_usd - before.spent_usd,
                      seconds=child.budget.spent_seconds - before.spent_seconds)
                if r.status == "paused":
                    set_status(ctx.conn, ctx.log, task, TaskStatus.PAUSED, r.reason)
                    return TaskResult(task.id, "paused", None, n, r.reason, r.approval_id)
            ok = child.status == TaskStatus.DONE
            why = None if ok else _judged_out(ctx, child.id)
            if why and item.get("returns", 0) < MAX_RETURNS:
                del item["child"]
                item.update(status="todo", returns=item.get("returns", 0) + 1, note=why)
                _save(d, items)
                ctx.log.append(task.id, "board.item_returned", {"item": item["id"], "child": child.id, "reasons": why})
                n += 1
                continue
            item["status"] = "done" if ok else "blocked"
            if not ok:
                item["note"] = why or f"task {child.id} {child.status.value}"
            _save(d, items)
            ctx.log.append(task.id, "board.item_done" if ok else "board.item_blocked",
                           {"item": item["id"], "child": child.id})
            n += 1
    except IntegrityError:
        set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "integrity_halt")
        raise
    except BoardError:
        set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "board_malformed")
        raise
    blocked = any(i["status"] == "blocked" for i in items)
    set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED if blocked else TaskStatus.DONE,
               "blocked items" if blocked else "")
    return TaskResult(task.id, "failed" if blocked else "done", _progress(items), n)


def unfinished(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT t.id FROM tasks t JOIN events e ON e.task_id = t.id "
        "WHERE e.type=? AND t.status='running' ORDER BY t.created_at", (_PIN,))]
