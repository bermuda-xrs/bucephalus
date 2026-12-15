from __future__ import annotations

import re
import time

# $/Mtok: input, output, cache read. A 5-minute cache write is 1.25x input.
# ponytail: pinned from Anthropic's list prices (2026-11-03); a config price wins, an unknown model costs 0
PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20), "claude-mythos-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 1.0), "claude-mythos-5-1": (10.0, 50.0, 1.0), "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50), "claude-opus-4": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10), "claude-sonnet-5": (2.0, 10.0, 0.20), "claude-sonnet-4": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4": (1.0, 5.0, 0.10),
    "fable": (8.0, 40.0, 0.20), "opus": (4.0, 20.0, 0.20), "sonnet": (2.0, 10.0, 0.10), "haiku": (0.10, 0.50, 0.01),
}
# prompt tokens over which every rate is multiplied
LONG = {"claude-haiku-5-5": (100_000, 5.0), "haiku": (100_000, 5.0)}
PLAN_KINDS = frozenset({"claude_cli"})
WARN_AT = 0.8
_KEYS = ("input_cost_per_mtok", "output_cost_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok")


class BudgetStop(RuntimeError):
    pass


def billing(cfg) -> str:
    return "plan" if cfg.kind in PLAN_KINDS or getattr(cfg, "auth", None) == "siwc" else "api"


def price_vector(cfg) -> dict[str, float]:
    own = cfg.cost_vector()
    if any(own.values()):
        return own
    model = cfg.model.split("/")[-1].removesuffix("[1m]")
    key = max((k for k in PRICES if model == k or model.startswith(k + "-")), key=len, default=None)
    if key is None:
        return own
    i, o, r = PRICES[key]
    v = dict(zip(_KEYS, (i, o, r, i * 1.25)))
    if key in LONG:
        v["long_over"], v["long_x"] = LONG[key]
    return v


def run_root(conn, task_id: str) -> str:
    return conn.execute(
        """WITH RECURSIVE up(id, parent_id) AS (SELECT id, parent_id FROM tasks WHERE id=?
             UNION ALL SELECT t.id, t.parent_id FROM tasks t JOIN up ON t.id = up.parent_id)
           SELECT id FROM up WHERE parent_id IS NULL""", (task_id,)).fetchone()[0]


def _tree(root: str) -> str:
    return ("WITH RECURSIVE run(id) AS (SELECT ? UNION ALL SELECT t.id FROM tasks t JOIN run ON t.parent_id = run.id) "
            "SELECT c.task_id, COUNT(*), COALESCE(SUM(c.input_tokens),0), COALESCE(SUM(c.output_tokens),0), "
            "COALESCE(SUM(c.cache_read_tokens),0), COALESCE(SUM(c.cache_write_tokens),0), "
            "COALESCE(SUM(CASE WHEN c.billing='plan' THEN 0 ELSE c.cost_usd END),0), "
            "COALESCE(SUM(CASE WHEN c.billing='plan' THEN c.cost_usd ELSE 0 END),0) "
            "FROM calls c JOIN run ON c.task_id = run.id GROUP BY c.task_id")


_FIELDS = ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "api_usd", "plan_usd")


def run_ledger(conn, task_id: str) -> dict:
    root = run_root(conn, task_id)
    items = {r[0]: dict(zip(_FIELDS, r[1:])) for r in conn.execute(_tree(root), (root,))}
    out = {k: sum(i[k] for i in items.values()) for k in _FIELDS}
    seen = out["input_tokens"] + out["cache_read_tokens"]
    return {"run_id": root, **out, "cache_hit_rate": out["cache_read_tokens"] / seen if seen else None,
            "items": items}


def run_budget(ctx, task_id: str) -> float:
    root = run_root(ctx.conn, task_id)
    if root not in ctx._run_budgets:  # noqa: SLF001
        spec = ctx.config.resolve_state("runs") / root / "spec.md"
        m = spec.is_file() and re.search(r"^\s*budget_usd\s*:\s*\$?([0-9]+(?:\.[0-9]+)?)\s*$",
                                         spec.read_text(encoding="utf-8"), re.M | re.I)
        ctx._run_budgets[root] = float(m.group(1)) if m else ctx.config.cost.run_budget_usd  # noqa: SLF001
    return ctx._run_budgets[root]  # noqa: SLF001


def _spent(ctx, task_id: str) -> tuple[float, float]:
    return run_ledger(ctx.conn, task_id)["api_usd"], run_budget(ctx, task_id)


def check_before(ctx, task_id: str) -> None:
    spent, cap = _spent(ctx, task_id)
    if spent >= cap:
        raise BudgetStop(f"run budget ${cap:.2f} spent (${spent:.4f})")


def check_after(ctx, task_id: str, cost: float) -> None:
    spent, cap = _spent(ctx, task_id)
    if spent - cost < cap * WARN_AT <= spent < cap:
        ctx.log.append(task_id, "budget.warning", {"spent_usd": round(spent, 6), "budget_usd": cap})
        from . import stream

        stream.publish(task_id, "notice", {"text": f"run budget {spent / cap:.0%} spent (${spent:.2f} of ${cap:.2f})"})


def validate_plan_limit(cfg) -> None:
    p = cfg.cost.on_plan_limit
    if p == "ask":
        return
    m = re.fullmatch(r"auto:(api|local):(.+)", p)
    if not m:
        raise ValueError(f"cost.on_plan_limit={p!r}: use ask, auto:api:<backend> or auto:local:<backend>")
    kind, name = m.groups()
    b = cfg.backends.get(name)
    if b is None:
        raise ValueError(f"cost.on_plan_limit names {name!r}, which is not a configured backend")
    if billing(b) == "plan":
        raise ValueError(f"cost.on_plan_limit: {name!r} is a subscription too; it never moves to another account")
    if (b.trust_tier == "local") != (kind == "local"):
        raise ValueError(f"cost.on_plan_limit: {name!r} is a {b.trust_tier} backend, not {kind}")


def switch_targets(ctx, limited: str) -> list[tuple[str, str]]:
    return [("local" if b.cfg.trust_tier == "local" else "api", n) for n, b in sorted(ctx.backends.items())
            if n != limited and billing(b.cfg) == "api"]


def ask_plan_limit(ctx, task, limited: str, error: str) -> str | None:
    import json
    import uuid

    now = time.time()
    ctx.conn.execute("UPDATE approvals SET status='denied', decided_at=?, consumed_at=? "
                     "WHERE task_id=? AND tool='plan_limit' AND consumed_at IS NULL", (now, now, task.id))
    ids = []
    for kind, n in switch_targets(ctx, limited):
        aid = "a_" + uuid.uuid4().hex[:12]
        ctx.conn.execute(
            """INSERT INTO approvals(id, task_id, step_id, tool, args_json, preview, reason, status, decided_at,
                                     created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (aid, task.id, "0", "plan_limit", json.dumps({"from": limited, "to": n}),
             f"plan limit on {limited}: continue on {kind} backend {n}",
             f"{error}. Approve one to switch; leave them to wait for the limit to reset.", "pending", None, now))
        ids.append(aid)
    ctx.conn.commit()
    ctx.log.append(task.id, "plan_limit.asked", {"backend": limited, "choices": len(ids)})
    return ids[0] if ids else None


def chose(ctx, task, args: dict) -> None:
    ctx.plan_switch[args["from"]] = args["to"]
    ctx.log.append(task.id, "backend.switched", {"from": args["from"], "to": args["to"], "why": "plan_limit",
                                                 "how": "asked"})
    now = time.time()
    ctx.conn.execute("UPDATE approvals SET status='denied', decided_at=?, consumed_at=? "
                     "WHERE task_id=? AND tool='plan_limit' AND status='pending'", (now, now, task.id))
    ctx.conn.commit()


def login(backend) -> dict | None:
    probe = getattr(backend, "login_status", None)
    if billing(backend.cfg) != "plan" or probe is None:
        return None
    try:
        s = probe() or {}
    except Exception:  # noqa: BLE001
        s = {}
    return {"logged_in": bool(s.get("logged_in")), "plan": s.get("plan")}
