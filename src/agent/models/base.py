from __future__ import annotations

import logging
import os
import re
import time
from email.utils import parsedate_to_datetime
from typing import Callable, Protocol, runtime_checkable
from urllib.parse import urlparse

from .. import keystore
from ..config import BackendConfig
from ..cost import Price, price
from ..kernel.types import ModelResponse, TokenUsage

log = logging.getLogger(__name__)

CUT = frozenset({"length", "max_tokens", "max_output_tokens", "model_context_window_exceeded"})

OTHERS = re.compile(r"^(ANTHROPIC|OPENAI|XAI|GH|GITHUB|COPILOT|CLAUDE_CODE|AWS|AZURE|GOOGLE|GCLOUD|CLOUDSDK|CLOUD_ML|VERTEX)_"
                    r"|_KEY$|_TOKEN$|_PAT$|SECRET|PASSWORD|PASSPHRASE|CREDENTIAL", re.I)
TOO_LONG = re.compile(r"context[ _-]?(length|window|size|limit)|maximum context|(long|\b\d+[km]) context|\btoo (long|large)\b"
                      r"|(prompt|input|output)[ _-]tokens?[ _-](count|limit)", re.I)


def child_env(who: str, hide: re.Pattern | None = None, keep: frozenset[str] = frozenset()) -> dict[str, str]:
    env = {k: v for k, v in keystore.scrubbed(dict(os.environ)).items()
           if k.upper() in keep or not (OTHERS.search(k) or (hide and hide.search(k)))}
    if gone := sorted(set(os.environ) - set(env)):
        log.info("%s: not passed to the child: %s", who, ", ".join(gone))
    return env


def retry_after(headers) -> float:
    raw = str(headers.get("retry-after") or "").strip()
    try:
        return max(float(raw), 0.0)
    except ValueError:
        pass
    try:
        return max(parsedate_to_datetime(raw).timestamp() - time.time(), 0.0)
    except (ValueError, OverflowError, OSError):
        return 0.0


@runtime_checkable
class Backend(Protocol):
    name: str
    price: Price
    cfg: BackendConfig
    account: str | None
    login_command: str | None

    def complete(
        self,
        prefix: str,
        tail: str,
        tools: list[dict] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        schema: dict | None = None,
        on_chunk: Callable[[str], None] | None = None,
    ) -> ModelResponse: ...

    def measure_throughput(self) -> float: ...

    def login(self) -> dict | None: ...


class BackendBase:
    account: str | None = None
    login_command: str | None = None

    def __init__(self, name: str, cfg: BackendConfig):
        self.name = name
        self.cfg = cfg
        self.price = price(cfg)

    def login_status(self) -> dict | None:
        return None

    def login(self) -> dict | None:
        if self.cfg.billing != "plan":
            return None
        try:
            s = self.login_status() or {}
        except Exception:  # noqa: BLE001
            s = {}
        return {"logged_in": bool(s.get("logged_in")), "plan": s.get("plan")}

    @property
    def trust_tier(self) -> str:
        return self.cfg.trust_tier

    @property
    def context_window(self) -> int:
        return self.cfg.budgeted_window

    def default_max_tokens(self) -> int:
        return self.cfg.max_output_tokens

    def measure_throughput(self) -> float:
        return self.cfg.assumed_tokens_per_sec

    def _output_room(self, max_tokens: int) -> int:
        # thinking is spent from the same allowance, so a small request would leave none for the answer
        cap = self.cfg.max_output_tokens
        return cap if self.cfg.thinking == "adaptive" else min(max_tokens, cap)

    def _not_the_users(self, url: str) -> None:
        from .local import Refused, mine

        try:
            mine(url, 443 if urlparse(url).scheme == "https" else 80)
        except Refused as e:
            raise BackendError(str(e)) from None

    def _refuse_no_answer(self, text: str, tools: list[dict] | None, cut: bool) -> None:
        # in native tool mode any reply without a tool call is the final answer
        if not (tools and self.cfg.needs_action_envelope and self.cfg.tool_call_mode == "native"):
            return
        if cut:
            raise BackendError(f"{self.name} reached its output limit before the answer was complete; "
                               "raise max_output_tokens on this backend")
        if not text.strip():
            raise (BackendError if text else Retryable)(f"{self.name} sent an empty reply")

    def _response(self, text: str, usage: TokenUsage, t0: float, raw: dict, **more) -> ModelResponse:
        return ModelResponse(
            text=text,
            usage=usage,
            backend=self.name,
            wall_ms=int((time.time() - t0) * 1000),
            raw=raw,
            **more,
        )


_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.I)
MIN_SECRET = 8
_ADDRESS = re.compile(r"""://(?:[^\s/?#]{0,2000}@)?([^\s?#'"<>]{0,4000})(?:[?#][^\s'"<>]*)?""")


def bare(text: str) -> str:
    return _ADDRESS.sub(r"://\1", text)


def without_keys(text: str) -> str:
    env = dict(os.environ)
    kept = keystore.scrubbed(env)
    values = [v for k, v in env.items()
              if _SECRET_NAME.search(k) or (k not in kept and not k.upper().startswith("ANTHROPIC_"))]
    values += [keystore.get(n) or "" for n in keystore.names()]
    forms = {f for v in map(str.strip, values) for f in (v, repr(v)[1:-1], repr(v.encode())[2:-1])}
    for f in sorted(forms, key=len, reverse=True):
        if len(f) >= MIN_SECRET:
            text = text.replace(f, "[key removed]")
    return text


class BackendError(RuntimeError):
    def __init__(self, msg: str = ""):
        super().__init__(without_keys(bare(str(msg))))


class Retryable(BackendError):
    def __init__(self, msg: str, after: float = 0.0):
        super().__init__(msg)
        self.after = after


class PlanLimit(BackendError):
    outcome = "plan_limit"

    def __init__(self, msg: str, backend: str = ""):
        super().__init__(msg)
        self.backend = backend


class Billing(BackendError):
    pass


class NotLoggedIn(BackendError):
    pass
