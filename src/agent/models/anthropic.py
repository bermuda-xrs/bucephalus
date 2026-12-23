from __future__ import annotations

import json
import time
from contextlib import contextmanager

from ..config import BackendConfig
from ..cost import price, price_of
from ..kernel.types import ModelResponse, TokenUsage
from . import tiers
from .base import BackendBase, BackendError, Retryable
from .stall import StallWatch, injected_stall, injecting_timeout, next_call_index


@contextmanager
def _drops(streamed, timeouts: bool = False):
    import anthropic

    try:
        yield
    except (anthropic.APIConnectionError, anthropic.APIStatusError) as e:
        status = getattr(e, "status_code", None)
        if (streamed() or (isinstance(e, anthropic.APITimeoutError) and not timeouts)
                or (status is not None and status not in (408, 409, 429) and status < 500)):
            raise
        raise Retryable(f"api.anthropic.com {f'answered {status}' if status else 'could not be reached'}",
                        after=_retry_after(e)) from e


def _retry_after(e) -> float:
    try:
        return float(e.response.headers.get("retry-after") or 0)
    except (AttributeError, ValueError):
        return 0.0


class AnthropicBackend(BackendBase):
    def __init__(self, name: str, cfg: BackendConfig, client=None):
        super().__init__(name, cfg)
        self._client = client
        self.model = cfg.model

    @property
    def resolved(self) -> tiers.Resolved:
        if self._resolved is None:
            self._resolved = tiers.resolve(self.client, self.tier)
            if self.price == price_of(self.tier):
                self.price = price_of(self._resolved.id)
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
            self._client = anthropic.Anthropic(max_retries=0)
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
        if self.cfg.accepts_temperature:
            kwargs["temperature"] = temperature

        output_config: dict = {}
        if effort := tiers.effort_param(r, self.cfg.effort):
            output_config["effort"] = effort
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if output_config:
            kwargs["output_config"] = output_config

        if thinking := tiers.thinking_param(r, self.cfg.thinking, self.cfg.effort):
            kwargs["thinking"] = thinking

        watch = StallWatch(f"anthropic|{self.model}")
        n = next_call_index()
        injected = injected_stall(n, watch.baseline)
        if injected is not None:
            raise injected
        import anthropic

        try:
            if injecting_timeout(n):
                raise anthropic.APITimeoutError(None)
            with _drops(lambda: watch.n), self.client.messages.stream(**kwargs) as stream:
                for text in stream.text_stream:
                    if on_chunk is not None and text:
                        on_chunk(text)
                    watch.count(text)
                    watch.judge()
                resp = stream.get_final_message()
        except anthropic.APITimeoutError as e:
            raise watch.timeout_as_stall("api.anthropic.com", e, t0) from e
        watch.finish(resp.usage.output_tokens)

        if getattr(resp, "stop_reason", None) == "refusal":
            details = getattr(resp, "stop_details", None)
            cat = getattr(details, "category", None) if details else None
            raise BackendError(f"model declined the request (category={cat})")

        usage = TokenUsage(
            input_tokens=resp.usage.input_tokens,
            output_tokens=resp.usage.output_tokens,
            cache_read_tokens=getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(resp.usage, "cache_creation_input_tokens", 0) or 0,
        )
        return self._response(
            action_or_text(resp),
            usage,
            t0,
            {"stop_reason": getattr(resp, "stop_reason", None),
             "model": getattr(resp, "model", self.model)},
        )


def action_or_text(resp) -> str:
    call = next((b for b in getattr(resp, "content", []) or [] if getattr(b, "type", None) == "tool_use"), None)
    if call is None:
        return extract_text(resp)
    return json.dumps({"kind": "action", "tool": call.name, "args": call.input or {}})


def extract_text(resp) -> str:
    out = []
    for block in getattr(resp, "content", []) or []:
        if getattr(block, "type", None) == "text":
            out.append(block.text)
    return "".join(out)
