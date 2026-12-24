from __future__ import annotations

import os

from fastapi import FastAPI

from ...context import AgentContext
from ..guard import ALLOW_REMOTE_ENV, AccessGuard, keep_tokens_out_of_the_log, resolve_token
from . import channels, console, conversations, intake, runs, schedules, settings, suites, tasks

GRACEFUL_SHUTDOWN_S = 1


def create_app(ctx: AgentContext) -> FastAPI:
    app = FastAPI(title="Bucephalus", version="0.1.0")
    app.state.ctx = ctx
    intake.install(app)
    keep_tokens_out_of_the_log()

    token = resolve_token(ctx.config.root)
    allow_remote = os.environ.get(ALLOW_REMOTE_ENV, "") == "1"
    app.state.token = token
    app.add_middleware(AccessGuard, token=token, allow_remote=allow_remote)

    for group in (tasks, runs, conversations, settings, schedules, channels, console, suites):
        group.register(app, ctx)
    return app


def console_url(port: int, token: str, host: str = "127.0.0.1") -> str:
    return f"http://{host}:{port}/#token={token}"


def serve(config_path: str = "config.yaml", host: str = "127.0.0.1", port: int = 8901) -> None:
    import uvicorn

    from ..system import hold_console_lock

    ctx = AgentContext.open(config_path)
    hold_console_lock(ctx)
    uvicorn.run(create_app(ctx), host=host, port=port,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)
