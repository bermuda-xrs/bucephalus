from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class GithubPolicy:
    mode: Literal["auto", "manual", "plan"] = "auto"
    merge: Literal["never", "ask", "when-green"] = "when-green"
    app_id: int | None = None
    installation_id: int | None = None

    @property
    def plan_first(self) -> bool:
        return self.mode == "plan"

    @property
    def ask_each_step(self) -> bool:
        return self.mode != "auto"

    @property
    def push_asks(self) -> bool:
        return self.mode != "auto"

    def client(self, gh, repo: str, task_id: str = ""):
        from . import app

        if not app.wanted(self):
            return gh
        app.ready(self)
        return gh.with_token(lambda: app.token(self, task_id, repo))

    def auto_push_by(self, user: str) -> str:
        return f"auto (setting github.mode, set by {user})"
