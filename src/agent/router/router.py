from __future__ import annotations

from .profile import estimate_seconds


class Router:
    def __init__(self, ctx):
        self.ctx = ctx

    def choose(self, purpose: str, task=None, step: int = 0):
        ctx = self.ctx
        if purpose not in set(ctx.config.local_allowlist):
            return ctx.backends["cloud"]

        tier = ctx.active_local_tier()
        if tier is None:
            return ctx.backends["cloud"]
        if tier == "laptop" and purpose not in set(ctx.config.laptop_allowlist):
            return ctx.backends["cloud"]

        est_s = estimate_seconds(ctx, tier, purpose)
        if task is not None and task.budget.remaining_seconds() < est_s:
            return ctx.backends["cloud"]
        return ctx.backends[tier]
