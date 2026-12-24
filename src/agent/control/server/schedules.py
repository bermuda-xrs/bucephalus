from __future__ import annotations


from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, FiniteFloat

from ...kernel.types import Budget, TaskContract



class NewSchedule(BaseModel):
    spec: str
    goal: str
    scope: str = "work"
    budget_usd: FiniteFloat | None = None


def register(app: FastAPI, ctx) -> None:
    @app.post("/schedules")
    def post_schedule(body: NewSchedule) -> dict:
        from ... import schedule as sched

        lim = ctx.config.limits
        try:
            sid = sched.add(ctx.conn, body.spec,
                            TaskContract(goal=body.goal, artifact_scope=[body.scope or "work"]),
                            Budget(usd=lim.default_task_budget_usd if body.budget_usd is None else body.budget_usd,
                                   seconds=lim.default_task_budget_seconds), anchor=ctx.anchor)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": sid}

    @app.put("/schedules/{sid}")
    def put_schedule(sid: str, body: NewSchedule) -> dict:
        from ... import schedule as sched

        old = next((s for s in sched.active(ctx.conn) if s["id"] == sid), None)
        if old is None:
            raise HTTPException(404, "no such active schedule")
        if not sched.sealed(ctx.anchor, old):
            raise HTTPException(409, f"this schedule cannot be edited: {sched.UNSEALED}")
        contract = TaskContract.model_validate_json(old["contract_json"])
        budget = Budget.model_validate_json(old["budget_json"])
        scope = contract.artifact_scope
        if "scope" in body.model_fields_set:
            scope = list(dict.fromkeys([body.scope or "work", *scope[1:]]))
        if body.budget_usd is not None:
            budget = budget.model_copy(update={"usd": body.budget_usd})
        try:
            new = sched.replace(ctx.conn, sid, body.spec,
                                contract.model_copy(update={"goal": body.goal, "artifact_scope": scope}),
                                budget, anchor=ctx.anchor)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if new is None:
            raise HTTPException(404, "no such active schedule")
        return {"id": new, "replaced": sid}

    @app.post("/schedules/{sid}/pause")
    def pause_schedule(sid: str) -> dict:
        from ... import schedule as sched

        if not any(s["id"] == sid for s in sched.active(ctx.conn)):
            raise HTTPException(404, "no such active schedule")
        if not sched.pause(ctx.conn, sid):
            raise HTTPException(409, "already paused")
        return {"id": sid, "paused": True}

    @app.post("/schedules/{sid}/resume")
    def resume_schedule(sid: str) -> dict:
        from ... import schedule as sched

        if not any(s["id"] == sid for s in sched.active(ctx.conn)):
            raise HTTPException(404, "no such active schedule")
        if not sched.resume(ctx.conn, sid):
            raise HTTPException(409, "not paused")
        return {"id": sid, "paused": False}

    @app.post("/schedules/{sid}/run")
    def run_schedule(sid: str) -> dict:
        from ... import schedule as sched

        try:
            out = sched.run_now(ctx, sid)
        except LookupError:
            raise HTTPException(404, "no such active schedule") from None
        except sched.Busy as e:
            raise HTTPException(409, str(e)) from None
        if "error" in out:
            raise HTTPException(409, f"not run: {out['error']}")
        return out

    @app.delete("/schedules/{sid}")
    def delete_schedule(sid: str) -> dict:
        from ... import schedule as sched

        if not sched.remove(ctx.conn, sid):
            raise HTTPException(404, "no such active schedule")
        return {"removed": sid}
