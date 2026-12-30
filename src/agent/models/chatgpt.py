from __future__ import annotations

from .. import siwc
from .base import BackendError, NotLoggedIn, PlanLimit, Retryable
from .openai_compat import OpenAICompatibleBackend


class ChatGPTBackend(OpenAICompatibleBackend):
    account = "ChatGPT"
    login_command = "bucephalus login chatgpt"
    sends_temperature = False
    sends_max_output_tokens = False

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
        if code == "subscription_sharing_user_not_eligible":
            return BackendError(
                f"this ChatGPT account, workspace or its policy does not allow plan usage. {e}")
        if code in ("subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"):
            return Retryable(str(e))
        if code == "subscription_sharing_unsupported_capability":
            return BackendError(f"unsupported capability. {e}")
        return e
