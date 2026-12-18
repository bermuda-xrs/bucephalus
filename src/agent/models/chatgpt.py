from __future__ import annotations

from .. import siwc
from .base import BackendError, NotLoggedIn, PlanLimit
from .openai_compat import OpenAICompatibleBackend


class ChatGPTBackend(OpenAICompatibleBackend):
    account = "ChatGPT"
    login_command = "bucephalus login chatgpt"
    sends_temperature = False

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Authorization": f"Bearer {siwc.bearer(self._client)}"}

    def login_status(self) -> dict:
        return siwc.status()

    def _typed(self, code, status: int, detail: str) -> BackendError:
        e = super()._typed(code, status, detail)
        if code == "subscription_sharing_usage_limit_exceeded":
            return PlanLimit(f"ChatGPT plan usage limit reached; see {siwc.USAGE_URL}. {e}", self.name)
        if status == 401 or code == "subscription_sharing_invalid_user":
            return NotLoggedIn(f"{siwc.LOGIN}. {e}")
        return e
