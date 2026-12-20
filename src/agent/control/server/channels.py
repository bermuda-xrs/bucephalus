from __future__ import annotations


from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel




class WebhookIn(BaseModel):
    name: str
    goal: str
    scope: str = "work"


class EnabledIn(BaseModel):
    enabled: bool


class AllowIn(BaseModel):
    sender: str
    confirm: str


class GithubAllowIn(BaseModel):
    login: str
    list: str
    confirm: str


def register(app: FastAPI, ctx) -> None:
    def _hook_call(fn, *a):
        from .. import webhooks

        try:
            return fn(*a)
        except webhooks.Refused as e:
            raise HTTPException(e.status, str(e), headers=e.headers or None) from None

    @app.post("/hooks/{name}", status_code=202)
    async def post_hook(name: str, request: Request) -> dict:
        from starlette.concurrency import run_in_threadpool

        from .. import webhooks

        hook, headers = webhooks.receiver(ctx, name), dict(request.headers)
        await run_in_threadpool(_hook_call, hook.before_body, ctx, name, headers)
        declared = request.headers.get("content-length", "0")
        if not declared.isdigit() or int(declared) > webhooks.MAX_BODY:
            raise HTTPException(413, "too large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > webhooks.MAX_BODY:
                raise HTTPException(413, "too large")
        return await run_in_threadpool(_hook_call, hook.receive, ctx, name, headers, body)

    @app.get("/webhooks")
    def get_webhooks() -> dict:
        from .. import webhooks

        return {"hooks": webhooks.listing(ctx)}

    @app.post("/webhooks")
    def post_webhook(body: WebhookIn) -> dict:
        from .. import webhooks

        return _hook_call(webhooks.create, ctx, body.name, body.goal, body.scope)

    @app.post("/webhooks/{name}/enabled")
    def post_webhook_enabled(name: str, body: EnabledIn) -> dict:
        from .. import webhooks

        return _hook_call(webhooks.set_enabled, ctx, name, body.enabled)

    @app.delete("/webhooks/{name}")
    def delete_webhook(name: str) -> dict:
        from .. import webhooks

        return _hook_call(webhooks.delete, ctx, name)

    @app.post("/channels/telegram/allow")
    def post_allow(body: AllowIn) -> dict:
        from ...channel.telegram import allow_sender

        if not (body.sender.isascii() and body.sender.isdigit() and len(body.sender) <= 20):
            raise HTTPException(400, "a Telegram sender is a number")
        if body.confirm != body.sender:
            raise HTTPException(400, "type the sender id again to confirm")
        allow_sender(ctx.conn, body.sender)
        return {"sender": body.sender, "source": "console"}

    @app.delete("/channels/telegram/allow/{sender}")
    def delete_allow(sender: str) -> dict:
        from ...channel.telegram import revoke_sender

        if revoke_sender(ctx.conn, sender):
            return {"sender": sender, "removed": True}
        if sender in {str(x) for x in ctx.config.channels.telegram.allowed_senders}:
            raise HTTPException(409, "this sender is in your config; edit the config to remove it")
        raise HTTPException(404, "no such sender")

    @app.post("/channels/github/allow")
    def post_github_allow(body: GithubAllowIn) -> dict:
        from ...github import intake

        if body.list not in ("trigger", "merge"):
            raise HTTPException(400, "the list is trigger or merge")
        if body.confirm.strip().lower() != body.login.strip().lower():
            raise HTTPException(400, "type the login again to confirm")
        try:
            return {"login": intake.allow(ctx.conn, body.login, body.list), "list": body.list}
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/channels/github/allow/{lst}/{login}")
    def delete_github_allow(lst: str, login: str) -> dict:
        from ...github import intake

        if lst not in ("trigger", "merge"):
            raise HTTPException(400, "the list is trigger or merge")
        try:
            gone = intake.deny(ctx.conn, login, lst)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if not gone:
            raise HTTPException(404, f"{login} is not on {lst}")
        return {"login": login, "list": lst, "removed": True}
