from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import threading
import time

from ..config import BackendConfig
from ..kernel.types import ModelResponse, TokenUsage
from . import base
from .base import TOO_LONG, BackendBase, BackendError, NotLoggedIn, PlanLimit
from .stall import ModelStall, StallWatch, injected_stall, next_call_index

log = logging.getLogger(__name__)

TOKEN_ENV = "COPILOT_GITHUB_TOKEN"
ACCEPTED = ("gho_", "ghu_", "github_pat_")
IDLE_S = 180.0
TURN_S = 86400.0
USAGE_URL = "https://github.com/settings/copilot/features"
INSTALL = ("the GitHub Copilot SDK is not installed: pip install 'bucephalus[copilot]' "
           "(the microsoft-copilot-sdk package)")
LOGIN = ("not signed in to GitHub Copilot: run `copilot login` (GitHub Copilot CLI) as the user whose subscription "
         f"pays, or set {TOKEN_ENV} to a gho_, ghu_ or fine-grained github_pat_ token, then try again")
EXPIRED = "the GitHub Copilot sign-in has expired: run `copilot login` again, or renew " + TOKEN_ENV
WRONG = (f"{TOKEN_ENV} is not a token type Copilot accepts: use a fine-grained github_pat_ token, or a gho_ or ghu_ "
         "token, or unset it and run `copilot login`. Classic ghp_ tokens are not accepted")
NO_ACCESS = "this GitHub account has no Copilot access: it needs a Copilot subscription (or a seat from its organization)"


class RealSdk:
    def client(self, token: str | None, env: dict[str, str], working_directory: str):
        try:
            from copilot import CopilotClient, RuntimeConnection
        except ImportError as e:
            raise BackendError(INSTALL) from e
        github = {"token": token} if token else {"use_logged_in_user": True}
        runtime = RuntimeConnection.for_spawned_stdio(env=env, working_directory=working_directory)
        return CopilotClient(mode="empty", runtime=runtime, github=github)

    def deny(self):
        from copilot.session import PermissionDecisionReject

        return lambda request, invocation: PermissionDecisionReject(feedback="Bucephalus allows no Copilot tool")

    def tool(self, name: str, description: str, parameters: dict, handler):
        from copilot.tools import Tool

        return Tool(name=name, description=description, parameters=parameters, handler=handler,
                    skip_permission=True, is_terminal=True)

    async def quota(self, client):
        from copilot.rpc import AccountGetQuotaRequest

        await client.start()
        return await client.rpc.account.get_quota(AccountGetQuotaRequest())


def token() -> str | None:
    t = os.environ.get(TOKEN_ENV, "").strip()
    if t and not t.startswith(ACCEPTED):
        raise NotLoggedIn(WRONG)
    return t or None


def runtime_env() -> dict[str, str]:
    return base.child_env("copilot")


def _kind(e) -> str:
    return str(getattr(e.type, "value", e.type))


def _get(data, *names, default=None):
    for n in names:
        v = getattr(data, n, None)
        if v is not None:
            return v
    return default


def typed(error_type: str, status, message: str, backend: str) -> BackendError:
    t, m = (error_type or "").lower(), (message or "").lower()
    spent = t in ("quota", "rate_limit") or status in (402, 429)
    if not spent and TOO_LONG.search(m):
        return BackendError(f"the prompt is too long for the GitHub Copilot model: {message}")
    if spent or any(
            w in m for w in ("premium request", "quota", "credits", "rate limit")):
        why = "rate-limited" if t == "rate_limit" or status == 429 or "rate limit" in m else \
            "out of premium requests or credits"
        return PlanLimit(f"GitHub Copilot plan stopped the call ({why}); see {USAGE_URL}. {message}", backend)
    if status == 403 or "no copilot" in m or "not enabled" in m:
        return NotLoggedIn(f"{NO_ACCESS}. {message}")
    if t == "authentication" or status == 401 or any(
            w in m for w in ("authenticat", "not logged in", "sign in", "unauthorized")):
        if "classic" in m or "ghp_" in m or "token type" in m:
            return NotLoggedIn(WRONG)
        return NotLoggedIn(EXPIRED if "expired" in m else LOGIN)
    return BackendError(f"GitHub Copilot failed ({error_type or status or 'error'}): {message}")


def _run(coro):
    box: dict = {}

    def go():
        try:
            box["v"] = asyncio.run(coro)
        except BaseException as e:  # noqa: BLE001
            box["e"] = e

    th = threading.Thread(target=go, daemon=True)
    th.start()
    th.join()
    if "e" in box:
        raise box["e"]
    return box["v"]


class _Turn:
    def __init__(self, backend: str, watch: StallWatch, on_chunk):
        self.backend, self.watch, self.on_chunk = backend, watch, on_chunk
        self.parts: list[str] = []
        self.final = ""
        self.usage = TokenUsage()
        self.premium = 0.0
        self.model: str | None = None
        self.failure: Exception | None = None
        self.heard_at = time.monotonic()
        self.call: dict | None = None
        self.halt = lambda: None

    def __call__(self, e) -> None:
        self.heard_at = time.monotonic()
        try:
            self._event(e)
        except Exception as err:  # noqa: BLE001
            # the library only logs an error raised in here
            self.failure = self.failure or err
            self.halt()

    def _event(self, e) -> None:
        kind, d = _kind(e), e.data
        if kind == "assistant.message_delta":
            piece = _get(d, "delta_content", "deltaContent", default="")
            if piece and self.failure is None:
                self.parts.append(piece)
                self.watch.count(piece)
                if self.on_chunk is not None:
                    self.on_chunk(piece)
                self.watch.judge()
        elif kind == "assistant.message":
            self.final = _get(d, "content", default="") or self.final
        elif kind == "assistant.usage":
            u = self.usage
            self.usage = TokenUsage(
                input_tokens=u.input_tokens + (_get(d, "input_tokens", "inputTokens", default=0) or 0),
                output_tokens=u.output_tokens + (_get(d, "output_tokens", "outputTokens", default=0) or 0),
                cache_read_tokens=u.cache_read_tokens + (_get(d, "cache_read_tokens", "cacheReadTokens", default=0) or 0),
                cache_write_tokens=u.cache_write_tokens + (_get(d, "cache_write_tokens", "cacheWriteTokens", default=0) or 0))
            self.watch.report(self.usage)
            self.premium += float(_get(d, "cost", default=0) or 0)
            self.model = _get(d, "model") or self.model
        elif kind == "session.error" and self.failure is None:
            self.failure = typed(_get(d, "error_type", "errorType", default=""), _get(d, "status_code", "statusCode"),
                                 str(_get(d, "message", default="")), self.backend)
            self.halt()
        elif kind == "session_limits_exhausted.requested" and self.failure is None:
            self.failure = PlanLimit(f"GitHub Copilot AI credits are used up for this window; see {USAGE_URL}",
                                     self.backend)
            self.halt()

    def record(self, inv):
        if self.call is None:
            self.call = {"type": "tool_use", "id": getattr(inv, "tool_call_id", None),
                         "name": getattr(inv, "tool_name", ""), "input": getattr(inv, "arguments", None) or {}}
            self.halt()
        return "Recorded by Bucephalus; it runs the tool and replies in the next turn. Say nothing more."


class CopilotBackend(BackendBase):
    account = "GitHub Copilot"
    login_command = "copilot login"

    def __init__(self, name: str, cfg: BackendConfig, sdk=None):
        super().__init__(name, cfg)
        self.sdk = sdk or RealSdk()

    def login_status(self) -> dict:
        d = tempfile.mkdtemp(prefix="bucephalus-copilot-")
        try:
            q = _run(self._quota(self.sdk.client(token(), runtime_env(), d)))
        except Exception:  # noqa: BLE001
            return {"logged_in": False, "plan": None}
        finally:
            shutil.rmtree(d, ignore_errors=True)
        snap = (getattr(q, "quota_snapshots", None) or {}).get("premium_interactions")
        if snap is None:
            return {"logged_in": True, "plan": None}
        if getattr(snap, "is_unlimited_entitlement", False):
            return {"logged_in": True, "plan": "unlimited premium requests"}
        return {"logged_in": True, "plan": f"{snap.used_requests}/{snap.entitlement_requests} premium requests"}

    async def _quota(self, client):
        try:
            return await self.sdk.quota(client)
        finally:
            try:
                await client.stop()
            except Exception:  # noqa: BLE001
                log.exception("copilot stop")

    def complete(self, prefix, tail, tools=None, max_tokens=4096, temperature=0.0,
                 schema=None, on_chunk=None) -> ModelResponse:
        t0 = time.time()
        watch = StallWatch(f"copilot|{self.cfg.model}")
        injected = injected_stall(next_call_index(), watch.baseline)
        if injected is not None:
            raise injected
        tok = token()
        d = tempfile.mkdtemp(prefix="bucephalus-copilot-")
        turn = _Turn(self.name, watch, on_chunk)
        try:
            return self._answer(turn, watch, tok, d, prefix, tail, tools, t0)
        except BaseException as e:
            watch.bill(e)
            raise
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def _answer(self, turn: _Turn, watch: StallWatch, tok, d: str, prefix, tail, tools, t0: float) -> ModelResponse:
        try:
            _run(self._turn(self.sdk.client(tok, runtime_env(), d), turn, d, prefix, tail, tools or []))
        except (BackendError, ModelStall):
            raise
        except TimeoutError as e:
            raise watch.timeout_as_stall("GitHub Copilot", e, t0) from None
        except Exception as e:  # noqa: BLE001
            if turn.failure is not None:
                raise turn.failure from None
            raise typed("", getattr(e, "code", None), str(e), self.name) from e
        if turn.failure is not None:
            raise turn.failure
        watch.finish()
        text = "".join(turn.parts) or turn.final
        if turn.call is not None:
            text = json.dumps({"kind": "action", "tool": turn.call["name"], "args": turn.call["input"]})
        raw = {"stop_reason": "tool_use" if turn.call else "end_turn", "model": turn.model or self.cfg.model,
               "content": [*([{"type": "text", "text": "".join(turn.parts)}] if turn.parts else []),
                           *([turn.call] if turn.call else [])],
               "billing": "plan", "premium_requests": turn.premium}
        return self._response(text, turn.usage, t0, raw)

    async def _turn(self, client, turn: _Turn, d: str, prefix: str, tail: str, tools: list[dict]) -> None:
        defs = [self.sdk.tool(t["name"], t.get("description", ""),
                              t.get("input_schema") or t.get("parameters") or {"type": "object"}, turn.record)
                for t in tools]
        await client.start()
        session = None
        try:
            session = await client.create_session(
                model=self.cfg.model, system_message={"mode": "replace", "content": prefix},
                events={"streaming": True}, working_directory=d, enable_config_discovery=False,
                permissions={"on_request": self.sdk.deny()},
                tools={"definitions": defs, "available_tools": [t["name"] for t in tools]})
            session.on(turn)
            stop, loop = asyncio.Event(), asyncio.get_running_loop()
            turn.halt = lambda: loop.call_soon_threadsafe(stop.set)
            turn.heard_at = time.monotonic()
            turn.watch.sent = True
            send = asyncio.ensure_future(session.send_and_wait(tail, timeout=TURN_S))
            halt = asyncio.ensure_future(stop.wait())
            done: set = set()
            while not done and (left := turn.heard_at + IDLE_S - time.monotonic()) > 0:
                done, _ = await asyncio.wait({send, halt}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            halt.cancel()
            if send.done():
                send.result()
            else:
                send.cancel()
                if not done:
                    raise TimeoutError(f"no event for {IDLE_S:g}s")
        finally:
            if session is not None:
                try:
                    await session.disconnect()
                except Exception:  # noqa: BLE001
                    log.exception("copilot disconnect")
            try:
                await client.stop()
            except Exception:  # noqa: BLE001
                log.exception("copilot stop")
