from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, FiniteFloat

from ... import retries
from ...assure.monitor import flags as monitor_flags
from ...cost import BudgetStop, spend_view, spent_usd
from ...execute.loop import not_started, run_task
from ...kernel.tasks import create_task, pause
from ...kernel.types import Budget, TaskContract, TaskStatus
from ...models.base import BackendError
from ...plan.board import is_board
from ...plan.planner import approve_plan, draft_plan, load_plan, reject_plan
from ...runlock import RunLockBusy, task_lock
from ..events import stream_events, stream_many
from .aside import aside
from .shared import _runs, _runs_lock, task_or_404, to_run, with_reason


RETRY_NEWS_S = 60
ELSEWHERE = "This task is already running in another program, so it was not started here."
_drafts: dict[tuple[int, str], Future] = {}
_drafts_lock = threading.Lock()


def _busy(why: str) -> HTTPException:
    return HTTPException(409, why, headers={"X-Running": "1"})  # the page may pass over this 409 and no other


def _draft(ctx, task):
    try:
        return draft_plan(ctx, task)
    except (BackendError, BudgetStop) as e:
        ctx.log.append(task.id, "task.crashed", {"error": f"{type(e).__name__}: {e}", "during": "plan"})
        raise


def _draft_once(ctx, task):
    key = (id(ctx), task.id)
    with _drafts_lock:
        first = _drafts.get(key)
        if first is None:
            mine = _drafts[key] = Future()
    if first is not None:
        return first.result()
    try:
        mine.set_result(_draft(ctx, task))
    except BaseException as e:
        mine.set_exception(e)
        raise
    finally:
        with _drafts_lock:
            del _drafts[key]
    return mine.result()


class CreateTask(BaseModel):
    goal: str
    success_criterion: str = "always_pass"
    artifact_scope: list[str] = Field(default_factory=list)
    output_schema: dict = Field(default_factory=dict)
    budget_usd: FiniteFloat | None = None
    budget_seconds: int | None = None


class ApprovePlan(BaseModel):
    plan_id: str
    edits: list[dict] = Field(default_factory=list)


class RejectPlan(BaseModel):
    plan_id: str
    comment: str = ""


class Steer(BaseModel):
    correction: str


class Say(BaseModel):
    text: str


class Decide(BaseModel):
    decision: str


def register(app: FastAPI, ctx) -> None:
    @app.post("/tasks")
    def post_task(body: CreateTask) -> dict:
        contract = TaskContract(
            goal=body.goal,
            success_criterion=body.success_criterion,
            artifact_scope=body.artifact_scope,
            output_schema=body.output_schema,
        )
        budget = Budget(
            usd=ctx.config.limits.default_task_budget_usd if body.budget_usd is None else body.budget_usd,
            seconds=body.budget_seconds or ctx.config.limits.default_task_budget_seconds,
        )
        try:
            task = create_task(ctx.conn, ctx.log, contract, budget)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        out = {"task_id": task.id, "status": task.status.value}
        if not contract.artifact_scope:
            out["warning"] = ("no artifact_scope: this task may read or write no "
                              "file (an empty scope permits nothing)")
        return out

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str) -> dict:
        from ..conversations import conversation_of, from_record, shown_answer

        task = task_or_404(ctx, task_id)
        plan = load_plan(ctx, task_id)
        step = ctx.log.count(task_id, "model.called")
        answer = ctx.conn.execute(
            "SELECT content FROM artifacts WHERE task_id=? AND kind='answer' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        tokens = ctx.conn.execute(
            "SELECT COALESCE(SUM(input_tokens),0) + COALESCE(SUM(output_tokens),0) "
            "FROM calls WHERE task_id=?", (task_id,)).fetchone()[0]
        return with_reason(ctx, task_id, {
            "task_id": task.id,
            "status": task.status.value,
            "goal": task.contract.goal,
            "scope": task.contract.artifact_scope,
            "created_at": ctx.conn.execute("SELECT created_at FROM tasks WHERE id=?", (task_id,)).fetchone()[0],
            "budget": json.loads(task.budget.model_dump_json()),
            **spend_view(ctx.conn, task.id),
            "current_step": step,
            "plan_id": plan.id if plan else None,
            "answer": answer[0] if answer else None,
            "answer_shown": shown_answer(answer[0]) if answer else None,
            "tokens": tokens,
            "conversation_id": conversation_of(ctx.conn, task_id),
            **from_record(ctx, task_id),
        })

    @app.get("/tasks/{task_id}/stream")
    def stream(task_id: str, last_event_id: str | None = Header(default=None)) -> StreamingResponse:
        task_or_404(ctx, task_id)
        since = int(last_event_id) if last_event_id and last_event_id.isdigit() else -1
        return StreamingResponse(
            stream_events(ctx, task_id, since_seq=since, live=True),
            media_type="text/event-stream",
        )

    @app.get("/stream")
    def stream_tasks(task: list[str] = Query()) -> StreamingResponse:
        since = {}
        for one in task:
            task_id, _, seq = one.partition(":")
            task_or_404(ctx, task_id)
            since[task_id] = int(seq) if seq.isdecimal() else -1
        return StreamingResponse(stream_many(ctx, since), media_type="text/event-stream")

    @app.post("/tasks/{task_id}/plan")
    async def post_plan(task_id: str) -> dict:
        def body():
            task = task_or_404(ctx, task_id)
            try:
                plan = _draft_once(ctx, task)
            except BudgetStop as e:
                raise HTTPException(409, str(e)) from None
            return {"plan_id": plan.id, "plan": plan.body(), "rendered": plan.render()}
        return await aside(body)

    @app.post("/tasks/{task_id}/plan/approve")
    def post_approve(task_id: str, body: ApprovePlan) -> dict:
        task = task_or_404(ctx, task_id)
        plan = load_plan(ctx, task_id)
        if plan is None or plan.id != body.plan_id:
            raise HTTPException(409, "plan_id does not match the current draft")
        try:
            plan = approve_plan(ctx, task, plan, body.edits)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"plan_id": plan.id, "status": "approved"}

    @app.post("/tasks/{task_id}/run")
    async def post_run(task_id: str, background: bool = True) -> dict:
        def body(task_id):
            task_or_404(ctx, task_id)
            task_id = to_run(ctx, task_id)
            task = task_or_404(ctx, task_id)
            if ctx.config.autonomy.plan_required and ctx.approved_plan(task) is None:
                raise HTTPException(409, "autonomy.plan_required: approve a plan first")
            with _runs_lock:
                running = task_id in _runs and _runs[task_id].is_alive()
            refused = None if running else not_started(ctx, task)
            if refused is not None:
                raise HTTPException(409, refused.reason)
            again = None if running else retries.failed_before(ctx, task, is_board(ctx, task_id))
            if again is not None and again.n > again.limit:
                raise HTTPException(409, f"This task already used its {again.limit} retries. Raise limits.max_retries to allow more.")

            if not background:
                try:
                    result = run_task(ctx, task_id)
                except RunLockBusy:
                    raise _busy(ELSEWHERE) from None
                return {
                    "task_id": result.task_id, "status": result.status,
                    "answer": result.answer, "steps": result.steps,
                    "approval_id": result.approval_id,
                }

            with _runs_lock:
                if _runs.get(task_id) and _runs[task_id].is_alive():
                    raise _busy("this task is already running")
                try:
                    task_lock(ctx, task_id).acquire().release()
                except RunLockBusy:
                    raise _busy(ELSEWHERE) from None

                def _work() -> None:
                    try:
                        run_task(ctx, task_id)
                    except RunLockBusy:
                        pass  # another program took it a moment ago, and its record is the true one
                    except Exception as e:  # noqa: BLE001
                        ctx.log.append(task_id, "task.status_changed",
                                       {"status": "failed", "reason": f"{type(e).__name__}: {e}"})

                th = threading.Thread(target=_work, name=f"run-{task_id}", daemon=True)
                _runs[task_id] = th
                th.start()
            return {"task_id": task_id, "status": "running", "background": True}
        return await aside(body, task_id)

    @app.post("/tasks/{task_id}/steer")
    def post_steer(task_id: str, body: Steer) -> dict:
        from ...kernel.tasks import steer

        task_or_404(ctx, task_id)
        child = steer(ctx.conn, ctx.log, task_id, body.correction)
        return {"child_task_id": child.id, "parent_task_id": task_id}

    @app.post("/tasks/{task_id}/message")
    def post_task_message(task_id: str, body: Say) -> dict:
        from ...execute.say import SayError, say

        task_or_404(ctx, task_id)
        try:
            return say(ctx, task_id, body.text)
        except SayError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/tasks/{task_id}/pause")
    def post_pause(task_id: str) -> dict:
        task_or_404(ctx, task_id)
        status = pause(ctx.conn, task_id)
        if status == TaskStatus.PENDING:
            raise HTTPException(409, "This task has not started, so there is nothing to pause yet.")
        if status != TaskStatus.PAUSED:
            raise HTTPException(409, "This task is finished, so there is nothing to pause.")
        return {"task_id": task_id, "status": "paused"}

    @app.post("/tasks/{task_id}/pr")
    async def post_pr(task_id: str) -> dict:
        def body():
            from ...github.client import Gh
            from ...github.pr import pr_open
            from ...gitmode import GitModeError

            try:
                return pr_open(ctx, task_or_404(ctx, task_id), Gh(cwd=ctx.config.root))
            except GitModeError as e:
                raise HTTPException(409, str(e)) from e
        return await aside(body)

    @app.get("/approvals")
    def get_approvals(task_id: str | None = None) -> dict:
        return {"pending": ctx.pending_approvals(task_id)}

    @app.post("/approvals/{approval_id}")
    def post_approval(approval_id: str, body: Decide) -> dict:
        if body.decision not in ("approve", "deny"):
            raise HTTPException(400, "decision must be approve or deny")
        try:
            out = ctx.resolve_approval(approval_id, body.decision == "approve")
        except KeyError:
            raise HTTPException(404, "no such approval") from None
        run = to_run(ctx, out["task_id"])
        return {**out, "run": None if task_or_404(ctx, run).status == TaskStatus.DONE else run}

    @app.get("/alerts")
    def get_alerts() -> dict:
        from ...channel.telegram import recent_drops
        from ..panels import integrity_findings

        return {
            "integrity": integrity_findings(ctx),
            "retries": retries.recent(ctx, time.time() - RETRY_NEWS_S),
            "monitor": monitor_flags(ctx.conn),
            "channel_drops": recent_drops(ctx.conn, limit=25),
        }

    @app.get("/tasks")
    def list_tasks(limit: int = 60, q: str = "", archived: bool | None = None, bench: bool = True,
                   live: bool = False) -> dict:
        from ...security.origin import BENCH

        like = f"%{q.strip()}%"
        rows = ctx.conn.execute(
            """SELECT t.id, t.contract_json, t.status, t.created_at,
                      (SELECT p.status FROM plans p WHERE p.task_id = t.id
                       ORDER BY p.created_at DESC, p.rowid DESC LIMIT 1),
                      t.updated_at, x.conversation_id, c.title, c.archived, c.pinned,
                      (SELECT COUNT(*) FROM approvals a WHERE a.task_id = t.id AND a.status = 'pending')
               FROM tasks t LEFT JOIN conversation_tasks x ON x.task_id = t.id
                            LEFT JOIN conversations c ON c.id = x.conversation_id
              WHERE t.parent_id IS NULL AND (? OR (t.origin != ? AND t.contract_json NOT LIKE '%[arm:%'))
                AND (NOT ? OR t.status IN ('pending', 'running', 'paused'))
                AND (? IS NULL OR COALESCE(c.archived, 0) = ?)
                AND (? = '' OR t.contract_json LIKE ? OR c.title LIKE ?)
              ORDER BY t.created_at DESC, t.rowid DESC LIMIT ?""",
            (bench, BENCH, live, archived, archived, q.strip(), like, like, max(1, min(limit, 500)))
        ).fetchall()
        return {"tasks": [{"task_id": r[0], "goal": json.loads(r[1]).get("goal", ""),
                           "status": r[2], "created_at": r[3], "plan_status": r[4], "updated_at": r[5],
                           "spent_usd": spent_usd(ctx.conn, r[0]), "conversation_id": r[6],
                           "conversation": r[7], "archived": bool(r[8]), "pinned": bool(r[9]), "pending": r[10]}
                          for r in rows]}

    @app.get("/tasks/{task_id}/plan")
    def get_plan(task_id: str) -> dict:
        task_or_404(ctx, task_id)
        row = ctx.conn.execute(
            "SELECT status FROM plans WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,)).fetchone()
        plan = load_plan(ctx, task_id)
        if plan is None or row is None:
            raise HTTPException(404, "no plan drafted for this task")
        return {"plan_id": plan.id, "status": row[0], "plan": plan.body(),
                "rendered": plan.render()}

    @app.post("/tasks/{task_id}/plan/reject")
    def post_reject(task_id: str, body: RejectPlan) -> dict:
        task = task_or_404(ctx, task_id)
        plan = load_plan(ctx, task_id)
        if plan is None or plan.id != body.plan_id:
            raise HTTPException(409, "plan_id does not match the current draft")
        try:
            reject_plan(ctx, task, plan, body.comment)
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"plan_id": plan.id, "status": "rejected"}
