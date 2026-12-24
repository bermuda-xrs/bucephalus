from __future__ import annotations

import json
import time

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

from ..config import BackendConfig
from ..kernel.types import ModelResponse, TokenUsage
from .base import CUT, BackendBase, BackendError, Retryable, retry_after
from .stall import (
    ModelStall,
    StallWatch,
    injected_stall,
    injecting_timeout,
    next_call_index,
    reset_rates,  # noqa: F401
)


def _dropped():
    import httpx

    return (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)


DROPPED = _dropped()


def _refusal(r) -> BackendError:
    try:
        r.read()
        said = r.text[:300]
    except Exception:  # noqa: BLE001
        said = "<body unreadable>"
    msg = f"it answered {r.status_code}: {said}"
    if r.status_code == 429 or r.status_code >= 500:
        return Retryable(msg, after=retry_after(r.headers))
    return BackendError(msg)


class OllamaBackend(BackendBase):
    def __init__(self, name: str, cfg: BackendConfig, client: httpx.Client | None = None):
        super().__init__(name, cfg)
        self.model = cfg.model
        self.endpoint = (cfg.endpoint or "http://localhost:11434").rstrip("/")
        self._client = client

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
        self._not_the_users(self.endpoint)
        t0 = time.time()
        options: dict = {
            "temperature": temperature,
            "num_predict": self._output_room(max_tokens),
            "num_ctx": self.cfg.budgeted_window,
        }
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prefix},
                {"role": "user", "content": tail},
            ],
            "options": options,
            "keep_alive": self.cfg.keep_alive,
            "think": self.cfg.thinking == "adaptive",
        }
        if schema:
            body["format"] = schema
        if tools:
            body["tools"] = tools

        body["stream"] = True
        with StallWatch(f"{self.endpoint}|{self.model}") as watch:
            return self._call(body, tools, watch, on_chunk, t0)

    def _call(self, body: dict, tools: list[dict] | None, watch: StallWatch, on_chunk, t0: float) -> ModelResponse:
        n = next_call_index()
        injected = injected_stall(n, watch.baseline)
        if injected is not None:
            raise injected

        import httpx

        client = self._client or httpx
        parts: list[str] = []
        calls: list[dict] = []
        final: dict = {}
        try:
            if injecting_timeout(n):
                raise httpx.ReadTimeout(
                    "INJECTED transport timeout (BUCEPHALUS_INJECT_STALL)")
            watch.sent = True
            with client.stream("POST", f"{self.endpoint}/api/chat",
                               timeout=httpx.Timeout(connect=15.0, read=900.0,
                                                     write=30.0, pool=15.0),
                               json=body) as r:
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError:
                    raise _refusal(r) from None
                for line in r.iter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except ValueError:
                        continue
                    if chunk.get("error"):
                        raise Retryable(str(chunk["error"]))
                    calls += (chunk.get("message") or {}).get("tool_calls") or []
                    piece = (chunk.get("message") or {}).get("content") or ""
                    if piece:
                        parts.append(piece)
                        if on_chunk is not None:
                            on_chunk(piece)
                    watch.count(piece)
                    if chunk.get("done"):
                        final = chunk
                        break
                    watch.judge()
            if not final:
                raise Retryable("the stream ended before it was done")
        except ModelStall:
            raise
        except httpx.TimeoutException as e:
            raise watch.timeout_as_stall(self.endpoint, e, t0) from e
        except (Retryable, *DROPPED) as e:
            msg = f"ollama call failed at {self.endpoint}: {e}"
            raise (BackendError(msg) if parts or calls else Retryable(msg, after=getattr(e, "after", 0.0))) from e
        except Exception as e:  # noqa: BLE001
            raise BackendError(f"ollama call failed at {self.endpoint}: {e}") from e

        watch.report(TokenUsage(input_tokens=final.get("prompt_eval_count", 0) or 0,
                                output_tokens=final.get("eval_count", 0) or watch.n))
        text = "".join(parts)
        cut, lost = final.get("done_reason") in CUT, ""
        fn = (calls[0].get("function") or {}) if calls and isinstance(calls[0], dict) else {}
        if fn.get("name"):
            lost = "cut" if cut else ""
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args, lost = {}, lost or "broken"
            text = json.dumps({"kind": "action", "tool": fn["name"], "args": args})
        else:
            self._refuse_no_answer(text, tools, cut)
        watch.finish()
        return self._response(
            text,
            watch.usage,
            t0,
            {"done_reason": final.get("done_reason")},
            lost_call=lost,
        )

    def available(self) -> bool:
        try:
            import httpx

            self._not_the_users(self.endpoint)

            client = self._client or httpx
            r = client.get(f"{self.endpoint}/api/tags", timeout=2.0)
            return r.status_code == 200
        except Exception:  # noqa: BLE001
            return False
