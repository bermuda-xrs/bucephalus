from __future__ import annotations

import json
import re
import time

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

from .. import keystore
from ..config import BackendConfig
from ..kernel.types import ModelResponse, TokenUsage
from ..tokens import count_tokens
from .base import CUT, BackendBase, BackendError, Billing, Retryable, retry_after
from .ollama import DROPPED
from .stall import (
    ModelStall,
    StallWatch,
    injected_stall,
    injecting_timeout,
    next_call_index,
)


def to_openai_tools(tools: list[dict] | None) -> list[dict] | None:
    if not tools:
        return None
    out = []
    for t in tools:
        if t.get("type") == "function":
            out.append(t)
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or t.get("parameters")
                or {"type": "object", "properties": {}},
            },
        })
    return out


def to_responses_tools(tools: list[dict] | None) -> list[dict] | None:
    return [{"type": "function", **t["function"], "strict": False} for t in to_openai_tools(tools) or []] or None


def _usage(total, details, out) -> TokenUsage:
    # the server's input count includes the cached tokens; ours are priced apart
    cached = int((details or {}).get("cached_tokens") or 0)
    return TokenUsage(input_tokens=max(int(total or 0) - cached, 0), output_tokens=int(out or 0), cache_read_tokens=cached)


def _with_output(watch: StallWatch) -> TokenUsage:
    u = watch.usage or TokenUsage()
    return u if u.output_tokens else u.model_copy(update={"output_tokens": watch.n})


def _unreported(watch: StallWatch) -> int | None:
    return None if watch.exact else max(watch.n, count_tokens("".join(watch.heard)))


TRANSIENT = re.compile(r"server_error|rate_limit_exceeded|overloaded(_error)?|408|429|5\d\d")


class OpenAICompatibleBackend(BackendBase):
    sends_temperature = True
    sends_max_output_tokens = True

    def __init__(self, name: str, cfg: BackendConfig,
                 client: httpx.Client | None = None):
        super().__init__(name, cfg)
        self.model = cfg.model
        self.base_url = cfg.resolved_base_url
        self._client = client

    @property
    def endpoint(self) -> str:
        return self.base_url

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        env = self.cfg.api_key_env
        if env:
            key = keystore.get(env)
            if not key:
                raise BackendError(
                    f"backend {self.name!r} declares api_key_env={env!r} but "
                    f"{env} is unset — refusing to call an authenticated "
                    "endpoint anonymously"
                )
            h["Authorization"] = f"Bearer {key}"
        return h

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
        self._not_the_users(self.base_url)
        t0 = time.time()
        call = self._responses if self.cfg.api_mode == "responses" else self._chat
        with StallWatch(f"{self.base_url}|{self.model}") as watch:
            return call(prefix, tail, tools, max_tokens, temperature, schema, on_chunk, t0, watch)

    def _chat(self, prefix, tail, tools, max_tokens, temperature, schema, on_chunk, t0, watch) -> ModelResponse:
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prefix},
                {"role": "user", "content": tail},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
            self.cfg.max_tokens_field: self._output_room(max_tokens),
        }
        if self.cfg.accepts_temperature:
            body["temperature"] = temperature
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": schema,
                                "strict": False},
            }
        converted = to_openai_tools(tools)
        if converted:
            body["tools"] = converted

        read = _ChatStream(self, watch)
        text = self._stream("/chat/completions", body, read, on_chunk, t0, watch)
        cut, lost = read.finish_reason in CUT, ""
        if read.calls:
            first = read.calls[min(read.calls)]
            lost = _lost(cut, first["arguments"])
            text = json.dumps({"kind": "action", "tool": first["name"], "args": _args(first["arguments"])})
        else:
            self._refuse_no_answer(text, tools, cut)
        watch.finish()
        return self._response(
            text,
            _with_output(watch),
            t0,
            {"finish_reason": read.finish_reason, "usage_reported": watch.exact},
            lost_call=lost, unreported_output=_unreported(watch),
        )

    def _responses(self, prefix, tail, tools, max_tokens, temperature, schema, on_chunk, t0, watch) -> ModelResponse:
        body: dict = {"model": self.model, "instructions": prefix, "input": [{"role": "user", "content": tail}],
                      "stream": True, "store": False}
        if self.sends_max_output_tokens:
            body["max_output_tokens"] = self._output_room(max_tokens)
        if self.cfg.accepts_temperature and self.sends_temperature:
            body["temperature"] = temperature
        if schema:
            body["text"] = {"format": {"type": "json_schema", "name": "response", "schema": schema,
                                       "strict": False}}
        if converted := to_responses_tools(tools):
            body["tools"] = converted
            body["parallel_tool_calls"] = False
        read = _ResponsesStream(self, watch)
        said = self._stream("/responses", body, read, on_chunk, t0, watch)
        final = read.final or {}
        said = said or "".join(
            str(c.get("text", "")) for o in final.get("output") or [] if o.get("type") == "message"
            for c in o.get("content") or [] if c.get("type") == "output_text")
        blocks = [{"type": "tool_use", "id": c["call_id"], "name": c["name"], "input": _args(c["arguments"])}
                  for c in read.calls.values()]
        text = json.dumps({"kind": "action", "tool": blocks[0]["name"], "args": blocks[0]["input"]}) \
            if blocks else said
        reason = (final.get("incomplete_details") or {}).get("reason")
        cut = reason in CUT
        stop = "max_tokens" if cut else "tool_use" if blocks else "end_turn"
        lost = _lost(cut, next(iter(read.calls.values()))["arguments"]) if blocks else ""
        if not blocks:
            self._refuse_no_answer(said, tools, cut)
        watch.finish()
        return self._response(
            text,
            _with_output(watch),
            t0,
            {"stop_reason": stop, "model": self.model, "usage_reported": watch.exact,
             "content": [*([{"type": "text", "text": said}] if said else []), *blocks]},
            lost_call=lost, unreported_output=_unreported(watch),
        )

    def _stream(self, path: str, body: dict, read, on_chunk, t0: float, watch: StallWatch) -> str:
        n = next_call_index()
        injected = injected_stall(n, watch.baseline)
        if injected is not None:
            raise injected

        import httpx

        client = self._client or httpx
        parts: list[str] = []
        try:
            if injecting_timeout(n):
                raise httpx.ReadTimeout("INJECTED transport timeout (BUCEPHALUS_INJECT_STALL)")
            watch.sent = True
            with client.stream("POST", self.base_url + path,
                               timeout=httpx.Timeout(connect=15.0, read=900.0, write=30.0, pool=15.0),
                               headers=self._headers(), json=body) as r:
                self._raise_for_status(r)
                for line in r.iter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    try:
                        event = None if payload == "[DONE]" else json.loads(payload)
                    except ValueError:
                        continue
                    piece = read.feed(event)
                    watch.count(piece)
                    if read.over:
                        break
                    if piece is None:
                        continue
                    if piece:
                        parts.append(piece)
                        if on_chunk is not None:
                            on_chunk(piece)
                    if not read.settled:
                        watch.judge()
            read.end(bool(parts))
        except ModelStall:
            raise
        except httpx.TimeoutException as e:
            raise watch.timeout_as_stall(self.base_url, e, t0) from e
        except Retryable as e:
            if parts or read.calls:
                raise BackendError(str(e)) from e
            raise
        except BackendError:
            raise
        except DROPPED as e:
            raise (BackendError if parts or read.calls else Retryable)(read.failed(e)) from e
        except Exception as e:  # noqa: BLE001
            raise BackendError(read.failed(e)) from e
        return "".join(parts)

    def available(self) -> bool:
        try:
            import httpx

            self._not_the_users(self.base_url)
            client = self._client or httpx
            r = client.get(f"{self.base_url}/models",
                           headers=self._headers(), timeout=2.0)
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def _typed(self, code, status: int, detail: str) -> BackendError:
        msg = f"{self.base_url} returned {f'HTTP {status}' if status else 'an error'}{f' ({code})' if code else ''}: {detail}"
        if code == "insufficient_quota":
            return Billing(msg)
        again = status in (408, 409, 429) or status >= 500 if status else TRANSIENT.fullmatch(str(code or "server_error"))
        return (Retryable if again else BackendError)(msg)

    def _raise_for_status(self, r) -> None:
        if r.status_code < 400:
            return
        try:
            r.read()
            detail = r.text[:800]
        except Exception:  # noqa: BLE001
            detail = "<body unreadable>"
        try:
            err = json.loads(detail).get("error")
        except (ValueError, AttributeError):
            err = None
        code = (err.get("code") or err.get("type")) if isinstance(err, dict) else None
        e = self._typed(code, r.status_code, detail)
        if isinstance(e, Retryable):
            e.after = retry_after(r.headers)
        raise e


def _lost(cut: bool, raw: str) -> str:
    if cut:
        return "cut"
    try:
        json.loads(raw or "{}")
    except ValueError:
        return "broken"
    return ""


def _args(raw: str) -> dict:
    try:
        args = json.loads(raw or "{}")
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


class _ChatStream:
    def __init__(self, backend: OpenAICompatibleBackend, watch: StallWatch):
        self.backend = backend
        self.watch = watch
        self.base_url = backend.base_url
        self.calls: dict[int, dict] = {}
        self.refusal = ""
        self.finish_reason: str | None = None
        self.over = False

    @property
    def settled(self) -> bool:
        return bool(self.finish_reason)

    def feed(self, chunk: dict | None) -> str:
        if chunk is None:
            self.over = True
            return ""
        if err := chunk.get("error"):
            err = err if isinstance(err, dict) else {"message": str(err)}
            raise self.backend._typed(err.get("code") or err.get("type"), 0, err.get("message") or "")
        if (u := chunk.get("usage")) and u.get("prompt_tokens"):  # some servers send a usage of zeros
            self.watch.report(_usage(u.get("prompt_tokens"), u.get("prompt_tokens_details"), u.get("completion_tokens")))
        choices = chunk.get("choices") or []
        if not choices:
            return ""
        delta = choices[0].get("delta") or {}
        for tc in delta.get("tool_calls") or []:
            fn = tc.get("function") or {}
            c = self.calls.setdefault(tc.get("index", 0), {"name": "", "arguments": ""})
            c["name"] = fn.get("name") or c["name"]
            c["arguments"] += fn.get("arguments") or ""
            self.watch.heard += [fn.get("name") or "", fn.get("arguments") or ""]
        self.watch.heard += [delta.get("reasoning_content") or "", delta.get("refusal") or ""]
        self.finish_reason = choices[0].get("finish_reason") or self.finish_reason
        self.refusal += delta.get("refusal") or ""
        return delta.get("content") or ""

    def end(self, said: bool) -> None:
        if self.refusal or self.finish_reason == "content_filter":
            raise BackendError(f"model declined the request: {self.refusal or 'content_filter'}")
        if not self.over and not self.finish_reason:
            got = "" if said or self.calls else "no content and "
            raise Retryable(f"stream from {self.base_url} ended with {got}no finish_reason")

    def failed(self, e: Exception) -> str:
        return f"openai-compatible call failed at {self.base_url}: {e}"


class _ResponsesStream:
    settled = False

    def __init__(self, backend: OpenAICompatibleBackend, watch: StallWatch):
        self.backend = backend
        self.watch = watch
        self.calls: dict[str, dict] = {}
        self.final: dict | None = None
        self.refusal = ""
        self.over = False

    def feed(self, e: dict | None) -> str | None:
        if e is None:
            return None
        kind = e.get("type", "")
        if (u := (e.get("response") or {}).get("usage")) and u.get("input_tokens"):
            self.watch.report(_usage(u.get("input_tokens"), u.get("input_tokens_details"), u.get("output_tokens")))
        if kind == "response.output_text.delta":
            return e.get("delta") or ""
        if kind == "response.refusal.delta":
            self.refusal += e.get("delta") or ""
            self.watch.heard.append(e.get("delta") or "")
        elif kind in ("response.output_item.added", "response.output_item.done"):
            item = e.get("item") or {}
            if item.get("type") == "function_call":
                c = self._call(item.get("id") or item.get("call_id", ""))
                c["call_id"] = item.get("call_id") or c["call_id"]
                c["name"] = item.get("name") or c["name"]
                if kind.endswith("done") or item.get("arguments"):
                    c["arguments"] = item.get("arguments") or c["arguments"]
        elif kind == "response.function_call_arguments.delta":
            self._call(e.get("item_id", ""))["arguments"] += e.get("delta") or ""
            self.watch.heard.append(e.get("delta") or "")
        elif kind in ("response.completed", "response.incomplete"):
            self.final = e.get("response") or {}
            self.over = True
        elif kind in ("response.failed", "error"):
            err = (e.get("response") or {}).get("error") or e
            raise self.backend._typed(err.get("code"), 0, err.get("message") or "")
        return ""

    def _call(self, key: str) -> dict:
        return self.calls.setdefault(key, {"call_id": "", "name": "", "arguments": ""})

    def end(self, said: bool) -> None:
        if self.final is None:
            raise Retryable(f"stream from {self.backend.base_url} ended without response.completed")
        refusal = self.refusal or "".join(str(c.get("refusal") or "") for o in self.final.get("output") or []
                                          for c in o.get("content") or [])
        if refusal or (self.final.get("incomplete_details") or {}).get("reason") == "content_filter":
            raise BackendError(f"model declined the request: {refusal or 'content_filter'}")

    def failed(self, e: Exception) -> str:
        return f"responses call failed at {self.backend.base_url}: {type(e).__name__}: {e}"
