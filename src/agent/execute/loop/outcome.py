from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from ...kernel.integrity import checkpoint
from ...kernel.tasks import set_status
from ...kernel.types import Taint, TaskStatus
from ...ledger.artifacts import write_artifact
from ...assure.verifiers import inspects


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


def git_commit(ctx, task) -> str | None:
    if not ctx.config.git_mode:
        return None
    from ...gitmode import GitModeError, commit_scope, task_branch_where
    from ...who import plain, trailers, who

    wt, where, scopes = task_branch_where(ctx, task)
    branch = f"bucephalus/{task.id}"
    w = who(ctx, task)
    try:
        sha = commit_scope(where, scopes, branch, plain(f"bucephalus {task.id}: {task.contract.goal[:72]}") + "\n\n"
                           + "\n".join(trailers(w)), expect=wt.get("identity") if wt else None)
    except (GitModeError, OSError, subprocess.TimeoutExpired) as e:
        ctx.log.append(task.id, "git.skipped", {"why": str(e)[:300]})
        return None
    if sha:
        ctx.log.append(task.id, "git.committed", {"branch": branch, "sha": sha, "who": w})
    return sha


def _keep_final_state(ctx, task) -> None:
    if not ctx.config.mechanisms.shadow_checkpoints:
        return
    from ..shadow import ShadowRepo, ShadowUnavailable

    try:
        sha = ShadowRepo.for_task(ctx, task).checkpoint(f"{task.id} final")
    except ShadowUnavailable:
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
    set_status(ctx.conn, ctx.log, task, mapping.get(status, TaskStatus.FAILED), status)
    if mapping.get(status, TaskStatus.FAILED) != TaskStatus.PAUSED:
        ctx.end_session(task.id, status)
    checkpoint(ctx.log, ctx.anchor, task.id)

    ctx.record_skill_invocations(
        task.id, success=status in ("done", "done_unannounced"))
    if answer is not None:
        write_artifact(
            ctx.conn,
            task.id,
            "answer",
            answer if isinstance(answer, str) else json.dumps(answer, indent=2),
            Taint.TRUSTED,
            {"source": "final"},
        )
    return TaskResult(task.id, status, answer=answer, steps=steps, reason=status)
