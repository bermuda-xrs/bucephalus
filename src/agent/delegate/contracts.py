from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..assure.schema import refusal
from ..kernel.db import transaction
from ..kernel.events import EventLog
from ..kernel.types import Budget, Taint, TaskContract, TaskStatus
from ..security.exposure import child_policy


class DelegationRefused(ValueError):
    pass


@dataclass
class SubtaskPlan:
    goal: str
    estimated_irrelevant_tokens: int = 0
    output_schema: dict | None = None
    success_criterion: str | None = None
    budget: Budget | None = None
    is_tightly_coupled: bool = False
    artifact_scope: list[str] = field(default_factory=list)
    planned: bool = False


def scope_widens(parent_scope: list[str], child_scope: list[str]) -> list[str]:
    if not parent_scope:
        return list(child_scope)
    roots = [Path(os.path.abspath(x)) for x in parent_scope]

    def inside(entry: str) -> bool:
        p = Path(os.path.abspath(entry))
        return any(p == r or r in p.parents for r in roots)

    return [entry for entry in child_scope if not inside(entry)]


def may_delegate(ctx, task, subtask_plan: SubtaskPlan) -> tuple[bool, str]:
    if task.parent_id:
        return False, ("a delegated child may not delegate further; "
                       "unbounded depth is how a coordination failure becomes "
                       "a fork bomb")
    widened = scope_widens(task.contract.artifact_scope,
                           subtask_plan.artifact_scope or [])
    if widened:
        return False, (f"child asked for artifact_scope {widened} which the "
                       f"parent's {task.contract.artifact_scope} does not "
                       "cover; a child may narrow its scope, never widen it")
    if subtask_plan.success_criterion not in ctx.mesh.registry:
        return False, "no checkable success criterion"
    if subtask_plan.budget is None:
        return False, "no budget"
    if why := refusal(subtask_plan.success_criterion, subtask_plan.output_schema):
        return False, why
    if subtask_plan.planned:
        return True, "ok"
    if subtask_plan.estimated_irrelevant_tokens < ctx.config.limits.delegation_min_isolated_tokens:
        return False, "insufficient isolation benefit"
    if subtask_plan.output_schema is None:
        return False, "no typed output schema"
    if subtask_plan.is_tightly_coupled:
        return False, "tightly coupled — never delegate"
    return True, "ok"


@dataclass
class DelegationResult:
    artifact_id: str
    summary: str
    verified: bool
    tokens_used: int
    child_task_id: str = ""
    status: str = ""
    reason: str = ""
    approval_id: str | None = None
    taint: Taint = Taint.USER

    def render(self) -> str:
        status = "verified" if self.verified else "UNVERIFIED"
        return (
            f"[delegation → artifact {self.artifact_id} · {status} · "
            f"{self.tokens_used} tokens]\n{self.summary}"
        )


SUMMARY_TOKEN_CAP = 200


HEARD = ("hook.ran", "hook.denied", "hook.stop_blocked", "evaluator.returned")


def heard_taint(ctx, task_id: str) -> Taint:
    if ctx.log.has(task_id, *HEARD):  # their text is not kept, so a rebuilt tracker cannot know it
        return Taint.UNTRUSTED
    return ctx.taint_tracker(task_id).context_taint


def run_delegated(ctx, parent_task, subtask_plan: SubtaskPlan, child_id: str | None = None,
                  start: str = "HEAD", run=None) -> DelegationResult:
    from ..execute.loop import run_task
    from ..kernel.tasks import load_task, new_task_id

    ok, why = may_delegate(ctx, parent_task, subtask_plan)
    if not ok:
        raise DelegationRefused(f"delegation refused: {why}")
    try:
        child = load_task(ctx.conn, child_id) if child_id else None
    except KeyError:
        child = None
    if child is None:
        child = _open_child(ctx, parent_task, subtask_plan, child_id or new_task_id(), start)
    else:
        ctx.restrict_tools(child.id, child_policy(ctx.tool_policy(parent_task.id)))

    result = _ended(ctx, child) or (run or run_task)(ctx, child.id)
    if result.status in ("paused", "lease_lost"):
        return DelegationResult("", "", False, 0, child.id, result.status, result.reason, result.approval_id)
    return _close_child(ctx, parent_task, child, result)


def _ended(ctx, child):
    from ..execute.loop import TaskResult

    if child.status not in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.HALTED):
        return None
    row = ctx.conn.execute("SELECT content FROM artifacts WHERE task_id=? AND kind='answer' "
                           "ORDER BY created_at DESC, rowid DESC LIMIT 1", (child.id,)).fetchone()
    return TaskResult(child.id, child.status.value, answer=row[0] if row else None)


def _open_child(ctx, parent_task, subtask_plan: SubtaskPlan, child_id: str, start: str):
    from ..kernel.tasks import create_task

    scope = subtask_plan.artifact_scope or parent_task.contract.artifact_scope
    worktree = None
    grader, grader_copy = parent_task.contract.grader_dir, None
    if ctx.config.git_mode:
        from ..gitmode import WORKTREES, GitModeError, add_worktree, toplevel

        try:
            top = toplevel(ctx.config.root)
        except GitModeError as e:
            top = None
            ctx.log.append(parent_task.id, "git.skipped", {"why": str(e)[:300]})
        if top is not None:
            path, rel, ident = add_worktree(ctx.config.root, child_id, f"bucephalus/{child_id}", start)
            inner = [os.path.normpath(os.path.join(rel, s)) for s in scope]
            worktree = {"path": str(path), "scopes": inner, "branch": f"bucephalus/{child_id}", "identity": ident}
            scope = [os.path.join(WORKTREES, child_id, s).replace(os.sep, "/") for s in inner]
            if grader and not os.path.isabs(grader):
                grader_copy = os.path.normpath(os.path.join(WORKTREES, child_id, rel, grader)).replace(os.sep, "/")
    contract = TaskContract(
        goal=subtask_plan.goal,
        output_schema=subtask_plan.output_schema or {},
        success_criterion=subtask_plan.success_criterion or "always_pass",
        artifact_scope=scope,
        grader_dir=grader,
        grader_copy=grader_copy,
    )
    policy = child_policy(ctx.tool_policy(parent_task.id))
    with transaction(ctx.conn) as w:  # a child that is saved without its tool policy could be run by hand with every tool
        log = EventLog(w)
        child = create_task(w, log, contract, subtask_plan.budget, parent_id=parent_task.id, task_id=child_id)
        if worktree is not None:
            log.append(child.id, "git.worktree", worktree)
        log.append(child.id, "tools.restricted", policy.describe())
        log.append(
            parent_task.id,
            "delegation.opened",
            {"child_task_id": child.id, "goal": subtask_plan.goal[:200],
             "child_policy": policy.describe()},
        )
    ctx.restrict_tools(child.id, policy)
    return child


def _close_child(ctx, parent_task, child, result) -> DelegationResult:
    from ..execute.loop import is_done
    from ..ledger.artifacts import write_artifact

    answer_text = (
        result.answer
        if isinstance(result.answer, str)
        else json.dumps(result.answer or {}, indent=2)
    )
    taint = heard_taint(ctx, child.id)
    aid = write_artifact(
        ctx.conn, parent_task.id, "answer", answer_text, taint,
        {"from_child": child.id},
    )
    ctx.log.append(parent_task.id, "artifact.written", {"id": aid, "kind": "answer", "taint": taint.value})
    ctx.taint_tracker(parent_task.id).observe(answer_text, taint)
    summary = _bound(answer_text, SUMMARY_TOKEN_CAP)
    metrics = ctx.telemetry.metrics(child.id)

    ctx.log.append(
        parent_task.id,
        "delegation.closed",
        {
            "child_task_id": child.id,
            "artifact_id": aid,
            "verified": is_done(result.status),
            "tokens": metrics.paid_tokens + metrics.free_tokens,
        },
    )
    return DelegationResult(
        artifact_id=aid,
        summary=summary,
        verified=is_done(result.status),
        tokens_used=metrics.paid_tokens + metrics.free_tokens,
        child_task_id=child.id,
        status=result.status,
        taint=taint,
    )


def _bound(text: str, max_tokens: int) -> str:
    from ..tokens import count_tokens

    if count_tokens(text) <= max_tokens:
        return text
    approx_chars = int(max_tokens * 3.4)
    return text[:approx_chars].rstrip() + f"\n[... bounded to {max_tokens} tokens ...]"
