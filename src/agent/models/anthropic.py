from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager

from .. import keystore
from ..config import KEY_NAMES, BackendConfig
from ..cost import price
from ..kernel.types import ModelResponse, TokenUsage
from ..tokens import count_tokens
from . import tiers
from .base import CUT, BackendBase, BackendError, Billing, NotLoggedIn, Retryable, retry_after
from .stall import StallWatch, injected_stall, injecting_timeout, next_call_index

# thinking is spent from the same allowance; turn.py uses this floor for the same reason
MIN_ANSWER = 4096


# error types that arrive inside a stream, after HTTP 200
BUSY = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}


def _busy(e) -> bool:
    body = getattr(e, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    return isinstance(err, dict) and err.get("type") in BUSY


def _said(e) -> str:
    body = getattr(e, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    text = err.get("message") if isinstance(err, dict) else None
    return (text if isinstance(text, str) and text.strip() else str(e)).strip().rstrip(".")


def _refused(status: int, e, source: str) -> BackendError:
    text = f"api.anthropic.com answered {status}: {_said(e)}"
    if status == 401:
        return NotLoggedIn(f"{text}. The key {source} was not accepted. Correct it there, or save another one on the console's Keys page")
    if status == 402 or "credit balance" in text.lower():
        return Billing(f"{text}. Add credit under Billing at platform.claude.com, then try again")
    if status == 403:
        return BackendError(f"{text}. The key {source} may not do this. Allow it at platform.claude.com, or use another key")
    if status == 404:
        return BackendError(f"{text}. Check the model of this backend in the config")
    return BackendError(text)


def _of_the_library(e) -> bool:
    import anthropic
    import httpx

    return isinstance(e, (anthropic.AnthropicError, httpx.TransportError))


@contextmanager
def _drops(streamed, source: str = "", timeouts: bool = False):
    import anthropic
    import httpx

    try:
        yield
    # older versions of the library let the errors of httpx through once the answer has begun
    except (anthropic.APIConnectionError, anthropic.APIStatusError, httpx.TransportError) as e:
        status = getattr(e, "status_code", None)
        again = status is None or status in (408, 409, 429) or status >= 500 or (status == 200 and _busy(e))
        if isinstance(e, (anthropic.APITimeoutError, httpx.TimeoutException)) and not timeouts:
            raise
        if streamed() or not again:
            raise (_refused(status, e, source) if status else BackendError(f"api.anthropic.com broke off the answer: {e}")) from e
        raise Retryable(f"api.anthropic.com {f'answered {status}' if status else 'could not be reached'}",
                        after=retry_after(e.response.headers) if status else 0.0) from e
    except anthropic.AnthropicError as e:
        raise BackendError(f"the call to api.anthropic.com failed: {e}") from e


def _usage(u) -> TokenUsage:
    return TokenUsage(input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                      cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                      cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0)


def _note_partial(watch: StallWatch, stream) -> None:
    try:
        so_far = stream.current_message_snapshot
    except (AssertionError, AttributeError):
        return
    watch.usage = _usage(so_far.usage)
    watch.heard += [b.thinking if b.type == "thinking" else str(b.input) for b in so_far.content
                    if b.type in ("thinking", "tool_use")]


def _from_environment() -> tuple[str, dict[str, str]]:
    for k in ("api_key", "auth_token"):
        name = f"ANTHROPIC_{k.upper()}"
        if v := (os.environ.get(name) or "").strip():
            return f"from {name} in the environment or .env", {k: v}
    return "from the Anthropic sign-in on this computer", {}


def _can_sign_in(client) -> bool:
    headers = {k.lower(): v for k, v in client.default_headers.items() if isinstance(v, str)}
    key, token = headers.get("x-api-key") or "", headers.get("authorization") or ""
    return bool(getattr(client, "credentials", None) or key.strip() or token.removeprefix("Bearer ").strip())


def _tokens_for(cfg: BackendConfig, max_tokens: int, thinking: dict | None, prefix: str, tail: str) -> int:
    n = max(max_tokens, cfg.max_output_tokens)
    if n >= MIN_ANSWER or not thinking or thinking.get("type") == "disabled":
        return n
    return max(n, min(MIN_ANSWER, cfg.budgeted_window - count_tokens(prefix) - count_tokens(tail)))


class AnthropicBackend(BackendBase):
    def __init__(self, name: str, cfg: BackendConfig, client=None):
        super().__init__(name, cfg)
        self._client = client
        self._given = client is not None
        self._key: str | None = None
        self._source = ""
        self.model = cfg.model

    @property
    def resolved(self) -> tiers.Resolved:
        if self._resolved is None:
            client = self.client
            with _drops(lambda: 0, self._source, timeouts=True):
                try:
                    self._resolved = tiers.resolve(client, self.tier)
                except BackendError as e:
                    if _of_the_library(e.__cause__):
                        raise e.__cause__ from None
                    raise
            self.price = price(self.cfg.model_copy(update={"model": self._resolved.id}))
        return self._resolved

    @property
    def model(self) -> str:
        return self.resolved.id

    @model.setter
    def model(self, value: str) -> None:
        self.tier = value if value in tiers.TIERS else None
        self._resolved = None if self.tier else tiers.Resolved(value)
        self.cfg.model = value
        self.price = price(self.cfg)

    @property
    def client(self):
        if self._given:
            return self._client
        key = keystore.get(self.cfg.key_name)
        if self._client is None or key != self._key:  # a key can be saved or removed while the console runs
            client, self._source = self._connect(key)
            self._client, self._key = client, key
        return self._client

    def _connect(self, key: str | None):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover
            raise BackendError("pip install anthropic") from e
        name = self.cfg.key_name
        saved = f"from {name} in the environment or .env" if keystore.source(name) == "environment" else "from the Keys page"
        try:
            if key and self.cfg.api_key_env not in (None, KEY_NAMES[self.cfg.kind]):
                client, source = anthropic.Anthropic(max_retries=0, api_key=key), saved
            else:
                source, auth = _from_environment()
                client = anthropic.Anthropic(max_retries=0, **auth)
                if key and not _can_sign_in(client):
                    client, source = anthropic.Anthropic(max_retries=0, api_key=key), saved
        except anthropic.AnthropicError as e:
            raise NotLoggedIn(f"the Anthropic sign-in on this computer cannot be used: {e}") from e
        self._not_the_users(str(client.base_url))
        if not _can_sign_in(client):
            raise NotLoggedIn(f"backend {self.name!r} has no key for api.anthropic.com. Save {name} on the console's Keys page, "
                              "or set it in the environment, then try again")
        return client, source

    def complete(
        self,
        prefix: str,
        tail: str,
        tools: list[dict] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        schema: dict | None = None,
        on_chunk=None,
    ) -> ModelResponse:
        t0 = time.time()
        client, r = self.client, self.resolved

        kwargs: dict = {
            "model": self.model,
            "system": [
                {
                    "type": "text",
                    "text": prefix,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": tail}],
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}

        output_config: dict = {}
        if effort := tiers.effort_param(r, self.cfg.effort):
            output_config["effort"] = effort
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if output_config:
            kwargs["output_config"] = output_config

        thinking = tiers.thinking_param(r, self.cfg.thinking, self.cfg.effort)
        if thinking:
            kwargs["thinking"] = thinking
        kwargs["max_tokens"] = _tokens_for(self.cfg, max_tokens, thinking, prefix, tail)

        with StallWatch(f"anthropic|{self.model}") as watch:
            return self._call(client, kwargs, watch, on_chunk, t0)

    def _call(self, client, kwargs: dict, watch: StallWatch, on_chunk, t0: float) -> ModelResponse:
        n = next_call_index()
        injected = injected_stall(n, watch.baseline)
        if injected is not None:
            raise injected
        import anthropic
        import httpx

        try:
            if injecting_timeout(n):
                raise anthropic.APITimeoutError(None)
            watch.sent = True
            with _drops(lambda: watch.n, self._source), client.messages.stream(**kwargs) as stream:
                try:
                    for text in stream.text_stream:
                        watch.count(text)
                        if on_chunk is not None and text:
                            on_chunk(text)
                        watch.judge()
                    resp = stream.get_final_message()
                except BaseException:
                    _note_partial(watch, stream)
                    raise
        except (anthropic.APITimeoutError, httpx.TimeoutException) as e:
            raise watch.timeout_as_stall("api.anthropic.com", e, t0) from e
        watch.usage = _usage(resp.usage)
        if resp.stop_reason is None:
            raise (BackendError if watch.n else Retryable)(
                "the stream from api.anthropic.com ended before the answer was complete")
        watch.report(watch.usage)
        watch.finish()

        if resp.stop_reason == "refusal":
            details = getattr(resp, "stop_details", None)
            cat = getattr(details, "category", None) if details else None
            raise BackendError(f"model declined the request (category={cat})")

        return self._response(
            action_or_text(resp),
            watch.usage,
            t0,
            {"stop_reason": resp.stop_reason,
             "model": getattr(resp, "model", self.model)},
            lost_call=_lost(resp),
        )


def _call_in(resp):
    return next((b for b in getattr(resp, "content", []) or [] if getattr(b, "type", None) == "tool_use"), None)


def _lost(resp) -> str:
    # the library fills a cut call with the part that arrived, so the arguments look whole
    if _call_in(resp) is None:
        return ""
    return "cut" if resp.stop_reason in CUT else "broken" if resp.stop_reason == "schema_enforcement_failed" else ""


def action_or_text(resp) -> str:
    call = _call_in(resp)
    if call is None:
        return extract_text(resp)
    return json.dumps({"kind": "action", "tool": call.name, "args": call.input or {}})


def extract_text(resp) -> str:
    out = []
    for block in getattr(resp, "content", []) or []:
        if getattr(block, "type", None) == "text":
            out.append(block.text)
    return "".join(out)
