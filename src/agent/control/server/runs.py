from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ...instrument.report import run_report
from ...plan.review import decisions as review_decisions
from .shared import _runs, _runs_lock, task_or_404


# what the trace pane may show: an allowlist, so the monitor's own events never reach the page
TRACE_EVENTS = ("model.called", "model.returned", "model.thought", "tool.intent", "tool.receipt", "review.requested",
                "review.decided", "verify.passed",
                "verify.failed", "read_first.held", "edit_first.held",
                "compute_first.held", "pages.unread_held", "verify.continued", "stuck.warned",
                "stuck.detected", "hook.stop_blocked", "checkpoint.skipped", "evaluator.returned", "human.message_delivered",
                "human.approved", "human.denied", "tool.not_exposed", "hook.denied", "delegation.opened", "task.status_changed")


class Rewind(BaseModel):
    step: int | None = None
    event: int | None = None
    what: str = "both"


class PathIn(BaseModel):
    path: str


class Upload(BaseModel):
    path: str
    content_b64: str


class EditIn(BaseModel):
    path: str
    text: str
    base_sha256: str


def register(app: FastAPI, ctx) -> None:
    @app.get("/tasks/{task_id}/checkpoints")
    def get_checkpoints(task_id: str) -> list:
        from ...execute.rewind import list_checkpoints

        task_or_404(ctx, task_id)
        return [{k: c[k] for k in ("event", "at", "step", "sha", "entries")} for c in list_checkpoints(ctx, task_id)]

    @app.get("/tasks/{task_id}/calls")
    def get_calls(task_id: str) -> list:
        task_or_404(ctx, task_id)
        out, by_key = [], {}
        for e in ctx.log.events(task_id, "tool.intent", "tool.receipt"):
            etype, d = e["type"], e["payload"]
            if etype == "tool.intent":
                row = {"key": d.get("key", ""), "tool": d.get("tool"), "preview": d.get("preview", "")}
                out.append(row)
                by_key[row["key"]] = row
            elif d.get("key") in by_key:
                by_key[d["key"]].update(ok=bool(d.get("ok")), ms=d.get("wall_ms"))
        return out

    @app.get("/tasks/{task_id}/trace")
    def get_trace(task_id: str) -> list:
        task_or_404(ctx, task_id)
        return [{"seq": e["seq"], "type": e["type"], "data": e["payload"]} for e in ctx.log.events(task_id, *TRACE_EVENTS)]

    @app.get("/graph/overview")
    def get_overview(limit: int = Query(2000, ge=1, le=5000)) -> dict:
        from ..overview import overview

        return overview(ctx, limit)

    @app.get("/tasks/{task_id}/call")
    def get_call(task_id: str, key: str) -> dict:
        from ...ledger.artifacts import read_artifact

        task_or_404(ctx, task_id)
        row = ctx.log.first(task_id, "artifact.written", match={"key": key})
        art = read_artifact(ctx.conn, row["payload"].get("id")) if row else None
        if art is None:
            raise HTTPException(404, "no such call")
        rec = ctx.log.first(task_id, "tool.receipt", match={"key": key})
        receipt = rec["payload"] if rec else {}
        origin = json.loads(ctx.conn.execute("SELECT origin_json FROM artifacts WHERE id=?", (art["id"],)).fetchone()[0])
        text = art["content"]
        return {"tool": origin.get("tool"), "args": origin.get("args", {}), "result": text[:6000],
                "truncated": len(text) > 6000, "taint": art["taint"].value, "ok": receipt.get("ok"),
                "wall_ms": receipt.get("wall_ms")}

    @app.get("/tasks/{task_id}/diff")
    def get_diff(task_id: str, step: int | None = None) -> list:
        from ...execute.diffview import task_diffs

        task_or_404(ctx, task_id)
        return task_diffs(ctx, task_id, step)

    @app.post("/tasks/{task_id}/rewind")
    def post_rewind(task_id: str, body: Rewind) -> dict:
        from ...execute.rewind import RewindError, rewind, undo

        task_or_404(ctx, task_id)
        with _runs_lock:
            if _runs.get(task_id) and _runs[task_id].is_alive():
                raise HTTPException(409, "the task is running; pause it first")
        try:
            return undo(ctx, task_id) if body.what == "undo" else rewind(ctx, task_id, body.step, body.what, body.event)
        except RewindError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/metrics/{task_id}")
    def get_metrics(task_id: str) -> dict:
        task_or_404(ctx, task_id)
        return run_report(ctx.conn, ctx.telemetry, task_id)

    @app.get("/reviews/{task_id}")
    def get_reviews(task_id: str) -> dict:
        task_or_404(ctx, task_id)
        return {"decisions": review_decisions(ctx.conn, task_id)}

    @app.get("/tasks/{task_id}/files")
    def get_files(task_id: str, path: str = "") -> dict:
        from .. import files

        task = task_or_404(ctx, task_id)
        try:
            return files.browse(ctx, task, path or (task.contract.artifact_scope or [""])[0])
        except files.Refused as e:
            raise HTTPException(403, str(e)) from None
        except files.Missing:
            raise HTTPException(404, "no such file in this task's scope") from None
        except files.Unwritable as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/tasks/{task_id}/files")
    def post_files(task_id: str, body: Upload) -> dict:
        from .. import files

        task = task_or_404(ctx, task_id)
        try:
            return files.drop(ctx, task, body.path, body.content_b64)
        except files.Refused as e:
            raise HTTPException(403, str(e)) from None
        except files.Exists as e:
            raise HTTPException(409, str(e)) from None
        except files.Unwritable as e:
            raise HTTPException(400, str(e)) from None

    @app.put("/tasks/{task_id}/files")
    def put_files(task_id: str, body: EditIn) -> dict:
        from .. import files

        try:
            return files.edit(ctx, task_or_404(ctx, task_id), body.path, body.text, body.base_sha256)
        except files.Refused as e:
            raise HTTPException(403, str(e)) from None
        except files.Missing as e:
            raise HTTPException(404, f"nothing at {e}") from None
        except (files.Busy, files.Stale) as e:
            raise HTTPException(409, str(e)) from None
        except files.Unwritable as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/tasks/{task_id}/files/mkdir")
    def post_folder(task_id: str, body: PathIn) -> dict:
        from .. import files

        try:
            return files.make_folder(ctx, task_or_404(ctx, task_id), body.path)
        except files.Refused as e:
            raise HTTPException(403, str(e)) from None
        except files.Exists as e:
            raise HTTPException(409, str(e)) from None
        except files.Unwritable as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/tasks/{task_id}/files")
    def delete_file(task_id: str, path: str) -> dict:
        from .. import files

        try:
            return files.remove(ctx, task_or_404(ctx, task_id), path)
        except files.Refused as e:
            raise HTTPException(403, str(e)) from None
        except files.Missing as e:
            raise HTTPException(404, f"nothing at {e}") from None
        except files.Busy as e:
            raise HTTPException(409, str(e)) from None
