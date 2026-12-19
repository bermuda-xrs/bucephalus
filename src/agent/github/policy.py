from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class GithubPolicy:
    mode: Literal["auto", "manual", "plan"] = "auto"
    merge: Literal["never", "ask", "when-green"] = "when-green"

    @property
    def plan_first(self) -> bool:
        return self.mode == "plan"

    @property
    def ask_each_step(self) -> bool:
        return self.mode != "auto"

    @property
    def push_asks(self) -> bool:
        return self.mode != "auto"

    def auto_push_by(self, user: str) -> str:
        return f"auto (setting github.mode, set by {user})"
