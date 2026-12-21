from __future__ import annotations


from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ...kernel.types import Budget, TaskContract



class NewSchedule(BaseModel):
    spec: str
    goal: str
    scope: str = "work"
    budget_usd: float | None = None


def register(app: FastAPI, ctx) -> None:
    @app.post("/schedules")
    def post_schedule(body: NewSchedule) -> dict:
        from ... import schedule as sched

        lim = ctx.config.limits
        try:
            sid = sched.add(ctx.conn, body.spec,
                            TaskContract(goal=body.goal, artifact_scope=[body.scope or "work"]),
                            Budget(usd=body.budget_usd or lim.default_task_budget_usd,
                                   seconds=lim.default_task_budget_seconds), anchor=ctx.anchor)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": sid}

    @app.put("/schedules/{sid}")
    def put_schedule(sid: str, body: NewSchedule) -> dict:
        from ... import schedule as sched

        lim = ctx.config.limits
        try:
            new = sched.replace(ctx.conn, sid, body.spec,
                                TaskContract(goal=body.goal, artifact_scope=[body.scope or "work"]),
                                Budget(usd=body.budget_usd or lim.default_task_budget_usd,
                                       seconds=lim.default_task_budget_seconds), anchor=ctx.anchor)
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
        if out["action"] == "tampered":
            raise HTTPException(409, "this schedule changed after it was created, so it will not run; see Integrity")
        return out

    @app.delete("/schedules/{sid}")
    def delete_schedule(sid: str) -> dict:
        from ... import schedule as sched

        if not sched.remove(ctx.conn, sid):
            raise HTTPException(404, "no such active schedule")
        return {"removed": sid}
