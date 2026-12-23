from __future__ import annotations

import time
from typing import Callable, Protocol, runtime_checkable

from ..config import BackendConfig
from ..cost import Price, price
from ..kernel.types import ModelResponse, TokenUsage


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

    def _response(self, text: str, usage: TokenUsage, t0: float, raw: dict) -> ModelResponse:
        return ModelResponse(
            text=text,
            usage=usage,
            backend=self.name,
            wall_ms=int((time.time() - t0) * 1000),
            raw=raw,
        )


class BackendError(RuntimeError):
    pass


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
