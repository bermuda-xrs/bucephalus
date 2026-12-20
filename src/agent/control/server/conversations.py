from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .shared import _runs, _runs_lock, find_preset



class NewConversation(BaseModel):
    title: str = ""


class PatchConversation(BaseModel):
    title: str | None = None
    archived: bool | None = None
    pinned: bool | None = None


class ArchiveOlder(BaseModel):
    days: int = Field(ge=1, le=3650)
    dry_run: bool = False


class Message(BaseModel):
    text: str
    artifact_scope: list[str] = Field(default_factory=lambda: ["work"])
    budget_usd: float | None = None
    budget_seconds: int | None = None
    preset: str | None = None


class PhraseIn(BaseModel):
    phrase: str


class BranchIn(BaseModel):
    after_task: str


class MergeIn(BaseModel):
    other: str


def register(app: FastAPI, ctx) -> None:
    @app.get("/conversations")
    def get_conversations(q: str = "", archived: bool = False) -> dict:
        from .. import conversations as conv

        return {"conversations": conv.listing(ctx.conn, q, archived)}

    @app.post("/conversations")
    def post_conversation(body: NewConversation) -> dict:
        from .. import conversations as conv

        return conv.create(ctx.conn, body.title)

    @app.post("/conversations/{cid}/delete")
    def delete_conversation(cid: str, body: PhraseIn) -> dict:
        from ...kernel.removal import Refused, remove_tasks

        if body.phrase != "delete":
            raise HTTPException(400, "type delete to remove it")
        if not ctx.conn.execute("SELECT 1 FROM conversations WHERE id=?", (cid,)).fetchone():
            raise HTTPException(404, "no such conversation")
        ids = [r[0] for r in ctx.conn.execute("SELECT task_id FROM conversation_tasks WHERE conversation_id=?", (cid,))]
        with _runs_lock:
            if any(_runs.get(t) and _runs[t].is_alive() for t in ids):
                raise HTTPException(409, "a task in it is running; stop it first")
            try:
                out = remove_tasks(ctx, ids) if ids else {"removed": [], "events": 0}
            except Refused as e:
                raise HTTPException(e.status, str(e)) from None
            ctx.conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
            ctx.conn.commit()
        return out

    @app.post("/conversations/{cid}/branch")
    def branch_conversation(cid: str, body: BranchIn) -> dict:
        from .. import conversations as conv

        try:
            return conv.branch(ctx.conn, cid, body.after_task)
        except KeyError:
            raise HTTPException(404, "no such conversation, or the exchange is not in it") from None

    @app.post("/conversations/{cid}/merge")
    def merge_conversation(cid: str, body: MergeIn) -> dict:
        from .. import conversations as conv

        try:
            return conv.merge(ctx.conn, cid, body.other)
        except KeyError:
            raise HTTPException(404, "no such conversation") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/conversations/archive_older")
    def post_archive_older(body: ArchiveOlder) -> dict:
        from .. import conversations as conv

        return {"count": conv.archive_older(ctx.conn, body.days, body.dry_run)}

    @app.patch("/conversations/{cid}")
    def patch_conversation(cid: str, body: PatchConversation) -> dict:
        from .. import conversations as conv

        try:
            return conv.update(ctx.conn, cid, body.title, body.archived, body.pinned)
        except KeyError:
            raise HTTPException(404, "no such conversation") from None

    @app.get("/conversations/{cid}")
    def get_conversation(cid: str) -> dict:
        from .. import conversations as conv

        try:
            return conv.thread(ctx, cid)
        except KeyError:
            raise HTTPException(404, "no such conversation") from None

    @app.get("/conversations/{cid}/export")
    def export_conversation(cid: str, format: str = "md"):
        from fastapi.responses import Response

        from .. import conversations as conv

        if format not in ("md", "json"):
            raise HTTPException(400, "format is md or json")
        try:
            th = conv.thread(ctx, cid)
        except KeyError:
            raise HTTPException(404, "no such conversation") from None
        body = conv.markdown(th) if format == "md" else json.dumps(th, indent=2)
        kind = "text/markdown; charset=utf-8" if format == "md" else "application/json"
        return Response(body, media_type=kind, headers={
            "Content-Disposition": f'attachment; filename="conversation-{cid}.{format}"'})

    @app.post("/conversations/{cid}/messages")
    def post_message(cid: str, body: Message) -> dict:
        from .. import conversations as conv

        if not body.text.strip():
            raise HTTPException(400, "an empty message asks for nothing")
        preset = find_preset(ctx, body.preset, 400) if body.preset else None
        try:
            out = conv.add_message(ctx, cid, body.text.strip(), body.artifact_scope,
                                   body.budget_usd, body.budget_seconds)
        except KeyError:
            raise HTTPException(404, "no such conversation") from None
        if preset:
            from ...kernel.events import canonical, sha256_hex

            ctx.log.append(out["task_id"], "task.preset", {"name": body.preset, "sha256": sha256_hex(canonical(preset))})
        return out
