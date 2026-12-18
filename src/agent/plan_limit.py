from __future__ import annotations

from .kernel.asks import Answer, ask, withdraw
from .models.base import PlanLimit


def validate(cfg) -> None:
    name = cfg.cost.switch_to
    if name is None:
        return
    b = cfg.backends.get(name)
    if b is None:
        raise ValueError(f"cost.on_plan_limit names {name!r}, which is not a configured backend")
    if b.billing == "plan":
        raise ValueError(f"cost.on_plan_limit: {name!r} is a subscription too; it never moves to another account")
    if b.trust_tier != ("local" if cfg.cost.switch_tier == "local" else "cloud"):
        raise ValueError(f"cost.on_plan_limit: {name!r} is a {b.trust_tier} backend, not {cfg.cost.switch_tier}")


def route(ctx, b):
    return ctx.backends[ctx.plan_switch[b.name]] if b.name in ctx.plan_switch else b


def failover(ctx, task_id: str, b, e: PlanLimit) -> str:
    e = e if e.backend else PlanLimit(str(e), b.name)
    to = ctx.config.cost.switch_to
    if to is None:
        raise e
    _switch(ctx, task_id, b.name, to, ctx.config.cost.on_plan_limit)
    return to


def targets(ctx, limited: str) -> list[tuple[str, str]]:
    return [("local" if b.cfg.trust_tier == "local" else "api", n) for n, b in sorted(ctx.backends.items())
            if n != limited and b.cfg.billing == "api"]


def ask_switch(ctx, task, limited: str, error: str) -> str | None:
    withdraw(ctx.conn, task.id, "plan_limit", ("pending", "approved", "denied"))
    ids = [ask(ctx.conn, task.id, "plan_limit", {"from": limited, "to": n},
               f"plan limit on {limited}: continue on {kind} backend {n}",
               f"{error}. Approve one to switch; leave them to wait for the limit to reset.", asker="harness")
           for kind, n in targets(ctx, limited)]
    ctx.log.append(task.id, "plan_limit.asked", {"backend": limited, "choices": len(ids)})
    return ids[0] if ids else None


def answered(ctx, task, a: Answer) -> str:
    if a.approved:
        _switch(ctx, task.id, a.args["from"], a.args["to"], "asked")
        withdraw(ctx.conn, task.id, "plan_limit")
    return "approved" if a.approved else "denied"


def _switch(ctx, task_id: str, limited: str, to: str, how: str) -> None:
    ctx.plan_switch[limited] = to
    ctx.log.append(task_id, "backend.switched", {"from": limited, "to": to, "why": "plan_limit", "how": how})
