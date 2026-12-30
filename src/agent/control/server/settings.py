from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from .aside import aside
from .shared import _runs, _runs_lock, find_preset, refuse_while_running


PRESET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")
PRESET_SCOPE = re.compile(r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")


class LongFilesIn(BaseModel):
    mode: Literal["pages", "elide", "whole"]


class ConfigProposeIn(BaseModel):
    changes: dict


class ConfigApplyIn(BaseModel):
    hash: str
    phrase: str
    acks: list[str] = []


class KeyIn(BaseModel):
    value: str


class PresetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executor_model: str | None = None
    reviewer_model: str | None = None
    scope: str = "work"
    budget_usd: FiniteFloat | None = None
    budget_seconds: int | None = None
    accept_same_model: bool = Field(default=False, exclude=True)


class ModelIn(BaseModel):
    model: str
    slot: str = "cloud"


class Forget(BaseModel):
    text: str


class Accept(BaseModel):
    fingerprint: str


def register(app: FastAPI, ctx) -> None:
    @app.get("/context")
    def get_context(task_id: str | None = None) -> dict:
        from ..panels import context_meter

        return context_meter(ctx, task_id)

    @app.get("/memory")
    def get_memory() -> dict:
        from ..panels import memory

        return memory(ctx)

    @app.post("/memory/accept")
    def post_memory_accept(body: Accept) -> dict:
        from ...kernel.search import sync_memory
        from ...memory.store import BUSY, MemoryChangedOutside
        from ...runlock import RunLockBusy
        from ..panels import accept_memory

        try:
            out = accept_memory(ctx, body.fingerprint)
        except MemoryChangedOutside as e:
            raise HTTPException(409, str(e)) from None
        except RunLockBusy:
            raise HTTPException(409, BUSY) from None
        sync_memory(ctx.conn, ctx.memory)
        return out

    def _same_model(executor: str | None = None, reviewer: str | None = None) -> str | None:
        from ...plan.review import same_model

        auto, acts, checks = ctx.config.autonomy, ctx.backends.get("cloud"), None
        if auto.auto_review and acts:
            checks = ctx.backends.get(auto.auto_review_backend)
        if checks is None or not same_model(executor or acts.cfg.model, reviewer or checks.cfg.model):
            return None
        return ("The reviewer and the executor would be the same model. A model does not review its own actions, "
                "so every action it would review waits for you")

    def _local(body: ModelIn):
        from ...models import local
        from ...profiles import CLOUD_TAG, LOCAL

        b = ctx.backends.get(body.slot)
        server = b and local.server_of(b.cfg)
        if not server:
            raise HTTPException(400, f"{body.slot} is not marked as a local model server; add model_server: ollama to it in the config and restart")
        if ctx.config.profile == LOCAL and CLOUD_TAG.search(body.model):
            raise HTTPException(409, f"{body.model} runs in the cloud, and profile=local allows only models on this machine")
        try:
            return local, b, local.guard(server, [x.cfg for x in ctx.backends.values()])
        except local.Refused as e:
            raise HTTPException(403, str(e)) from None

    @app.get("/models")
    def get_models() -> dict:
        from ...models import local

        b = ctx.backends.get("cloud")
        servers = [local.status(e) for e in local.endpoints([x.cfg for x in ctx.backends.values()])]
        executor = b and {"slot": "cloud", "model": b.cfg.model, "endpoint": local.shown_server(b.cfg),
                          "local": local.server_of(b.cfg) is not None}
        srv = executor and next((s for s in servers if s["endpoint"] == executor["endpoint"]), None)
        if srv:
            executor.update(local.window_warning(srv["loaded"], b.cfg.model, b.cfg.budgeted_window) or {})
        rname = ctx.config.autonomy.auto_review_backend
        r = ctx.backends.get(rname) if rname != "cloud" else None
        reviewer = r and {"slot": rname, "model": r.cfg.model, "endpoint": local.shown_server(r.cfg),
                          "local": local.server_of(r.cfg) is not None}
        return {"servers": servers, "executor": executor, "reviewer": reviewer}

    @app.post("/models/run")
    async def post_model_run(body: ModelIn) -> dict:
        def go():
            local, b, endpoint = _local(body)
            try:
                out = local.run(endpoint, body.model, Path(ctx.config.root))
                out.update(local.window_warning([{"name": body.model, "context_length": out["context_length"]}],
                                                body.model, b.cfg.budgeted_window) or {})
                return out
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
            except local.Refused as e:
                raise HTTPException(503, str(e)) from None
            except Exception as e:  # noqa: BLE001
                raise HTTPException(502, f"the model server failed: {local.bare(str(e))}") from None
        return await aside(go)

    @app.post("/models/unload")
    async def post_model_unload(body: ModelIn) -> dict:
        def go():
            local, _, endpoint = _local(body)
            try:
                return local.unload(endpoint, body.model)
            except local.Refused as e:
                raise HTTPException(503, str(e)) from None
            except Exception as e:  # noqa: BLE001
                raise HTTPException(502, f"the model server failed: {local.bare(str(e))}") from None
        return await aside(go)

    @app.get("/presets")
    def get_presets() -> dict:
        return {"presets": [{"name": n, "body": json.loads(b), "updated_at": t} for n, b, t in
                            ctx.conn.execute("SELECT name, body_json, updated_at FROM presets ORDER BY name")]}

    @app.put("/presets/{name}")
    def put_preset(name: str, body: PresetIn) -> dict:
        import time as _time

        if not PRESET_NAME.fullmatch(name):
            raise HTTPException(400, "a preset name is 1 to 40 letters, digits, spaces, dots, dashes or underscores")
        if not PRESET_SCOPE.fullmatch(body.scope):
            raise HTTPException(400, "the workspace is a relative folder inside the project")
        if body.budget_usd is not None and not 0 <= body.budget_usd <= 1000:
            raise HTTPException(400, "the budget is $0 (free models only) to $1000")
        if body.budget_seconds is not None and not 0 < body.budget_seconds <= 86400:
            raise HTTPException(400, "the time budget is 1 second to 1 day")
        for m in (body.executor_model, body.reviewer_model):
            if m is not None and (not m.strip() or len(m) > 200 or "\n" in m):
                raise HTTPException(400, "a model name is one line of at most 200 characters")
        if not body.accept_same_model and (warning := _same_model(body.executor_model, body.reviewer_model)):
            raise HTTPException(409, f"Not saved. {warning}. Send accept_same_model to save it anyway.")
        ctx.conn.execute("INSERT OR REPLACE INTO presets(name, body_json, updated_at) VALUES (?,?,?)",
                         (name, json.dumps(body.model_dump()), _time.time()))
        ctx.conn.commit()
        return {"name": name, "body": body.model_dump()}

    @app.delete("/presets/{name}")
    def delete_preset(name: str) -> dict:
        find_preset(ctx, name)
        ctx.conn.execute("DELETE FROM presets WHERE name=?", (name,))
        ctx.conn.commit()
        return {"name": name, "removed": True}

    @app.post("/presets/{name}/apply")
    def apply_preset(name: str) -> dict:
        p = find_preset(ctx, name)
        wanted = [(slot, m) for slot, m in (("cloud", p.get("executor_model")),
                                            (ctx.config.autonomy.auto_review_backend, p.get("reviewer_model"))) if m]
        picked = []
        for slot, m in wanted:
            local, b, endpoint = _local(ModelIn(model=m, slot=slot))
            if m not in local.installed(endpoint):
                raise HTTPException(400, f"{m} is not installed on {local.bare(endpoint)}")
            picked.append((slot, b, m))
        with _runs_lock:
            if picked:
                refuse_while_running("apply the preset")
            for slot, b, m in picked:
                b.cfg.model = m
                b.model = m
                ctx.config.backends[slot].model = m
        return {"name": name, **p, "warning": _same_model()}

    @app.post("/models/select")
    def post_model_select(body: ModelIn) -> dict:
        local, b, endpoint = _local(body)
        if body.model not in local.installed(endpoint):
            raise HTTPException(400, f"{body.model} is not installed on {local.bare(endpoint)}")
        with _runs_lock:
            refuse_while_running("switch models")
            b.cfg.model = body.model
            b.model = body.model
            ctx.config.backends[body.slot].model = body.model
        return {"slot": body.slot, "model": body.model, "warning": _same_model()}

    @app.post("/settings/long_files")
    def post_long_files(body: LongFilesIn) -> dict:
        with _runs_lock:
            refuse_while_running("change this")
            ctx.config.long_files = body.mode
            ctx.config.profile_provenance["long_files"] = body.mode
        return {"mode": body.mode}

    @app.post("/memory/forget")
    def post_memory_forget(body: Forget) -> dict:
        from ...kernel.search import sync_memory
        from ...memory.store import BUSY, check_fingerprint, forget
        from ...runlock import RunLockBusy

        if not body.text.strip():
            raise HTTPException(400, "say what to forget")
        try:
            removed = forget(ctx.memory, body.text)
        except RunLockBusy:
            raise HTTPException(409, BUSY) from None
        sync_memory(ctx.conn, ctx.memory)
        return {"removed": removed, "blessing": check_fingerprint(ctx.memory)}

    @app.get("/mcp")
    def get_mcp() -> dict:
        from .. import mcp_page

        return mcp_page.listing(ctx)

    @app.post("/mcp/{name}/test")
    async def post_mcp_test(name: str) -> dict:
        def body():
            from .. import mcp_page

            if name not in ctx.config.mcp_servers:
                raise HTTPException(404, "no such configured server")
            busy = ctx.conn.execute("SELECT 1 FROM tasks WHERE status='running' LIMIT 1").fetchone()
            if busy or any(t.is_alive() for t in _runs.values()):
                raise HTTPException(409, "a task is running; test a server when it has finished")
            return mcp_page.test(ctx, name)
        return await aside(body)

    proposals: dict = {}

    def _config_call(fn, *a):
        from .. import config_page

        try:
            return fn(*a)
        except config_page.Refused as e:
            raise HTTPException(e.status, str(e)) from None

    @app.get("/config")
    def get_config() -> dict:
        from .. import config_page

        return _config_call(config_page.view, ctx)

    @app.post("/config/propose")
    def post_config_propose(body: ConfigProposeIn) -> dict:
        from .. import config_page

        return _config_call(config_page.propose, ctx, proposals, body.changes)

    @app.post("/config/apply")
    def post_config_apply(body: ConfigApplyIn) -> dict:
        from .. import config_page

        return _config_call(config_page.apply, ctx, proposals, body.hash, body.phrase, body.acks)

    @app.get("/keys")
    def get_keys() -> dict:
        from ... import keystore

        return {"keys": [{"name": n, "used_by": u, "set": keystore.source(n) is not None, "source": keystore.source(n)}
                         for n, u in sorted(keystore.declared(ctx.config).items())]}

    def _declared_key(name: str) -> None:
        from ... import keystore

        if name not in keystore.declared(ctx.config):
            raise HTTPException(404, f"{name} is not a key the config declares")

    @app.put("/keys/{name}")
    def put_key(name: str, body: KeyIn) -> dict:
        from ... import keystore

        _declared_key(name)
        from ...profiles import LOCAL, PROVIDER_CREDENTIALS

        if ctx.config.profile == LOCAL and name in PROVIDER_CREDENTIALS:
            raise HTTPException(409, "with profile local no key of a model provider can be saved; start the console with a config whose profile is mixed, such as config.yaml")
        try:
            keystore.put(name, body.value)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except keystore.Refused as e:
            raise HTTPException(409, str(e)) from None
        return {"name": name, "set": True}

    @app.delete("/keys/{name}")
    def delete_key(name: str) -> dict:
        from ... import keystore

        _declared_key(name)
        try:
            keystore.remove(name)
        except keystore.Refused as e:
            raise HTTPException(409, str(e)) from None
        return {"name": name, "set": False}
