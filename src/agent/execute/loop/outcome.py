from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ...kernel.integrity import checkpoint
from ...kernel.asks import answers
from ...kernel.db import transaction
from ...kernel.events import EventLog
from ...kernel.tasks import SUPERSEDED, charge, set_status, superseded
from ...kernel.types import TaskStatus
from ...ledger.artifacts import write_artifact
from ...assure.verifiers import inspects
from ...security.origin import GITHUB


class TaskPaused(Exception):
    def __init__(self, approval_id: str, reason: str):
        super().__init__(reason)
        self.approval_id = approval_id
        self.reason = reason


@dataclass
class TaskResult:
    task_id: str
    status: str
    answer: Any = None
    steps: int = 0
    reason: str = ""
    approval_id: str | None = None


def set_paused(ctx, task, reason: str) -> str:
    with transaction(ctx.conn) as w:  # a person can correct the task while its last step still runs; that reason stays
        reason = SUPERSEDED if superseded(w, task.id) else reason
        set_status(w, EventLog(w), task, TaskStatus.PAUSED, reason)
    return reason


def is_done(status: str) -> bool:
    return status in ("done", "done_unannounced")


def not_started(ctx, task) -> TaskResult | None:
    if task.status == TaskStatus.DONE:
        return TaskResult(task.id, "already_done", reason=(
            "This task is finished, so it was not started again. To go on, send a new request in the same conversation, "
            f'or correct it with: bucephalus steer {task.id} "what to change"'))
    if ctx.task_origin(task.id) == GITHUB and not ctx.config.git_mode:
        from ...github.intake import NEEDS_GIT_MODE

        return TaskResult(task.id, "refused", reason=NEEDS_GIT_MODE)
    if task.status != TaskStatus.PAUSED or answers(ctx.conn, task.id):
        return None
    # the harness's own questions (a plan limit) may be left open: starting again is how the user says "wait for the reset"
    row = ctx.conn.execute("SELECT id, tool FROM approvals WHERE task_id=? AND status='pending' AND asker='model' "
                           "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task.id,)).fetchone()
    return TaskResult(task.id, "paused", reason=f"approval required for {row[1]}", approval_id=row[0]) if row else None


def git_commit(ctx, task, empty: bool = True) -> str | None:
    if not ctx.config.git_mode:
        return None
    from ...gitmode import commit_scope, task_branch_where
    from ...who import plain, trailers, who

    branch = f"bucephalus/{task.id}"
    try:
        wt, where, scopes = task_branch_where(ctx, task)
        w = who(ctx, task)
        sha = commit_scope(where, scopes, branch, plain(f"bucephalus {task.id}: {task.contract.goal[:72]}") + "\n\n"
                           + "\n".join(trailers(w)), expect=wt.get("identity") if wt else None, empty=empty)
    except Exception as e:  # noqa: BLE001 - whatever git does, the task still has to end
        ctx.log.append(task.id, "git.skipped", {"why": str(e)[:300]})
        return None
    if sha:
        ctx.log.append(task.id, "git.committed", {"branch": branch, "sha": sha, "who": w})
    return sha


def _keep_final_state(ctx, task) -> None:
    if not ctx.config.mechanisms.shadow_checkpoints:
        return
    from ..rewind import save_files

    # a step that can change a file asks for a checkpoint first: without one there is no earlier state to compare with
    if not ctx.log.has(task.id, "checkpoint.shadow"):
        return
    try:
        sha = save_files(ctx, task, "final")
    except Exception as e:  # noqa: BLE001 - a lost checkpoint must not leave the task running
        ctx.log.append(task.id, "checkpoint.skipped", {"step": None, "why": str(e)[:200]})
        return
    if sha:
        ctx.log.append(task.id, "workspace.final", {"sha": sha})


def _final_sweep(ctx, task, status: str, best_answer, steps: int) -> TaskResult:
    kind = inspects(ctx.mesh.registry.get(task.contract.success_criterion))
    if kind == "nothing" or (not best_answer and kind != "workspace"):
        return finish(ctx, task, status, answer=best_answer, steps=steps)

    ok, report = _verify(ctx, task, best_answer if isinstance(best_answer, str)
                         else json.dumps(best_answer, indent=2) if best_answer
                         else "")
    if ok:
        ctx.log.append(task.id, "verify.unannounced_pass",
                       {"prior_status": status, "score": report.score})
        return finish(ctx, task, "done_unannounced",
                      answer=best_answer, steps=steps)
    return finish(ctx, task, status, answer=best_answer, steps=steps)


def _verify(ctx, task, artifact: str):
    r = ctx.mesh.verify(task, artifact)
    return r.passed, r


def finish(
    ctx, task, status: str, answer: Any = None, steps: int = 0
) -> TaskResult:
    from ...delegate.contracts import heard_taint
    from ...github.repair import round_open

    _keep_final_state(ctx, task)
    if not round_open(ctx.log, task.id):
        git_commit(ctx, task)
    mapping = {
        "done": TaskStatus.DONE,
        "done_unannounced": TaskStatus.DONE,
        "budget_exhausted": TaskStatus.FAILED,
        "max_steps": TaskStatus.FAILED,
        "plateau": TaskStatus.FAILED,
        "needs_replan": TaskStatus.PAUSED,
        "failed": TaskStatus.FAILED,
        "crashed": TaskStatus.FAILED,
        "model_stalled": TaskStatus.FAILED,
        "stuck": TaskStatus.FAILED,
    }
    charge(ctx.conn, ctx.log, task)
    if answer is not None:  # before the status: a finished task cannot be run again to get a lost answer
        write_artifact(ctx.conn, task.id, "answer", answer if isinstance(answer, str) else json.dumps(answer, indent=2),
                       heard_taint(ctx, task.id), {"source": "final"})
    if mapping.get(status, TaskStatus.FAILED) == TaskStatus.PAUSED:
        set_paused(ctx, task, status)
    else:
        set_status(ctx.conn, ctx.log, task, mapping.get(status, TaskStatus.FAILED), status)
        ctx.end_session(task.id, status)
    checkpoint(ctx.log, ctx.anchor, task.id)

    ctx.record_skill_invocations(
        task.id, success=is_done(status))
    return TaskResult(task.id, status, answer=answer, steps=steps, reason=status)
