from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager

from ..config import BackendConfig
from ..cost import price
from ..kernel.types import ModelResponse, TokenUsage
from . import tiers
from .base import CUT, BackendBase, BackendError, Retryable, retry_after
from .stall import StallWatch, injected_stall, injecting_timeout, next_call_index


# error types that arrive inside a stream, after HTTP 200
BUSY = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}


def _busy(e) -> bool:
    body = getattr(e, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    return isinstance(err, dict) and err.get("type") in BUSY


@contextmanager
def _drops(streamed, timeouts: bool = False):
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
            raise BackendError(f"api.anthropic.com {f'answered {status}' if status else 'broke off the answer'}: {e}") from e
        raise Retryable(f"api.anthropic.com {f'answered {status}' if status else 'could not be reached'}",
                        after=retry_after(e.response.headers) if status else 0.0) from e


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


def _trimmed_key() -> dict[str, str]:
    for k in ("api_key", "auth_token"):
        if v := os.environ.get(f"ANTHROPIC_{k.upper()}"):
            return {k: v.strip()} if v != v.strip() else {}
    return {}


class AnthropicBackend(BackendBase):
    def __init__(self, name: str, cfg: BackendConfig, client=None):
        super().__init__(name, cfg)
        self._client = client
        self.model = cfg.model

    @property
    def resolved(self) -> tiers.Resolved:
        if self._resolved is None:
            self._resolved = tiers.resolve(self.client, self.tier)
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
        if self._client is None:
            try:
                import anthropic
            except ImportError as e:  # pragma: no cover
                raise BackendError("pip install anthropic") from e
            client = anthropic.Anthropic(max_retries=0, **_trimmed_key())
            self._not_the_users(str(client.base_url))
            self._client = client
        return self._client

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
        with _drops(lambda: 0, timeouts=True):
            r = self.resolved

        kwargs: dict = {
            "model": self.model,
            "max_tokens": max(max_tokens, self.cfg.max_output_tokens),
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

        output_config: dict = {}
        if effort := tiers.effort_param(r, self.cfg.effort):
            output_config["effort"] = effort
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if output_config:
            kwargs["output_config"] = output_config

        if thinking := tiers.thinking_param(r, self.cfg.thinking, self.cfg.effort):
            kwargs["thinking"] = thinking

        with StallWatch(f"anthropic|{self.model}") as watch:
            return self._call(kwargs, watch, on_chunk, t0)

    def _call(self, kwargs: dict, watch: StallWatch, on_chunk, t0: float) -> ModelResponse:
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
            with _drops(lambda: watch.n), self.client.messages.stream(**kwargs) as stream:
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
