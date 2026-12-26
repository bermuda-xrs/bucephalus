from __future__ import annotations

import re
from dataclasses import dataclass

from .kernel.scope import run_root
from .instrument.telemetry import API_USD, PLAN_USD
from .kernel.types import Budget, TokenUsage

# $/Mtok: input, output, cache read, keyed by exact id. A 5-minute cache write is 1.25x input.
# ponytail: Anthropic's list prices (2026-12-23); a config price wins over the table
PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20), "claude-mythos-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 0.25), "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.0), "claude-mythos-5": (10.0, 50.0, 1.0),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50), "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50), "claude-opus-4-6": (5.0, 25.0, 0.50), "claude-opus-4-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10), "claude-sonnet-5": (2.0, 10.0, 0.20), "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
# prompt tokens over which every rate is multiplied
LONG = {"claude-haiku-5-5": (100_000, 5.0)}
WARN_AT = 0.8


class BudgetStop(RuntimeError):
    pass


@dataclass(frozen=True)
class Price:
    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    long_over: int | None = None
    long_x: float = 1.0
    estimated: bool = False

    def of(self, u: TokenUsage) -> float:
        usd = (u.input_tokens * self.input + u.output_tokens * self.output
               + u.cache_read_tokens * self.cache_read + u.cache_write_tokens * self.cache_write) / 1e6
        prompt = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
        return usd * self.long_x if self.long_over is not None and prompt > self.long_over else usd


OWN = {"input_cost_per_mtok", "output_cost_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok"}


def price(cfg) -> Price:
    if cfg.model_fields_set & OWN:
        i, stated = cfg.input_cost_per_mtok, cfg.model_fields_set
        return Price(i, cfg.output_cost_per_mtok, cfg.cache_read_per_mtok if "cache_read_per_mtok" in stated else i,
                     cfg.cache_write_per_mtok if "cache_write_per_mtok" in stated else i * 1.25)
    listed = price_of(cfg.model)
    return _highest(PRICES) if listed == Price() and cfg.bills_per_token else listed


def _highest(models) -> Price:
    i, o, r = (max(PRICES[m][k] for m in models) for k in range(3))
    return Price(i, o, r, i * 1.25, estimated=True)


def _newest(tier: str) -> str:
    from .models.tiers import tier_of

    return max((m for m in PRICES if tier_of(m) == tier), key=lambda m: [int(n) for n in re.findall(r"\d+", m)])


def price_of(model: str) -> Price:
    from .models.tiers import TIERS, bare, known, tier_of

    model = bare(model)
    if model in TIERS:
        model = known(model) or _newest(model)
    if model in PRICES:
        i, o, r = PRICES[model]
        return Price(i, o, r, i * 1.25, *LONG.get(model, (None, 1.0)))
    tier = tier_of(model)
    if tier is None:
        return Price()
    return _highest([m for m in PRICES if tier_of(m) == tier])


# read as `FROM run CROSS JOIN calls`: the order is fixed, because SQLite cannot know that a run is small and starts at the calls
_DOWN = "WITH RECURSIVE run(id) AS (SELECT ? UNION ALL SELECT t.id FROM tasks t JOIN run ON t.parent_id = run.id) "


def spent_usd(conn, task_id: str) -> float:
    return conn.execute(_DOWN + f"SELECT COALESCE(SUM({API_USD}),0) FROM run CROSS JOIN calls c ON c.task_id = run.id",
                        (task_id,)).fetchone()[0]


def spend_view(conn, task_id: str) -> dict:
    return {"spent_usd": spent_usd(conn, run_root(conn, task_id)), "task_usd": spent_usd(conn, task_id)}


def _tree(root: str) -> str:
    return (_DOWN + "SELECT c.task_id, COUNT(*), COALESCE(SUM(c.input_tokens),0), COALESCE(SUM(c.output_tokens),0), "
            "COALESCE(SUM(c.cache_read_tokens),0), COALESCE(SUM(c.cache_write_tokens),0), "
            f"COALESCE(SUM({API_USD}),0), COALESCE(SUM({PLAN_USD}),0) "
            "FROM run CROSS JOIN calls c ON c.task_id = run.id GROUP BY c.task_id")


_FIELDS = ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "api_usd", "plan_usd")


def run_ledger(conn, task_id: str) -> dict:
    root = run_root(conn, task_id)
    items = {r[0]: dict(zip(_FIELDS, r[1:])) for r in conn.execute(_tree(root), (root,))}
    out = {k: sum(i[k] for i in items.values()) for k in _FIELDS}
    seen = out["input_tokens"] + out["cache_read_tokens"] + out["cache_write_tokens"]
    return {"run_id": root, **out, "cache_hit_rate": out["cache_read_tokens"] / seen if seen else None,
            "items": items}


def _spent(ctx, task_id: str) -> tuple[float, float]:
    led = run_ledger(ctx.conn, task_id)
    row = ctx.conn.execute("SELECT budget_json FROM tasks WHERE id=?", (led["run_id"],)).fetchone()
    cap = ctx.config.cost.run_budget_usd
    return led["api_usd"], min(cap, Budget.model_validate_json(row[0]).usd) if row else cap


def check_before(ctx, task_id: str, b=None) -> None:
    spent, cap = _spent(ctx, task_id)
    if cap <= 0:
        if spent > 0 if b is None else b.cfg.billing == "api" and b.price != Price():
            raise BudgetStop("a budget of $0 is for free models only" + (f", and {b.name} is paid" if b else ""))
    elif spent >= cap:
        raise BudgetStop(f"run budget ${cap:.2f} spent (${spent:.4f})")


def _tell_estimated(ctx, task_id: str) -> None:
    row = ctx.conn.execute("SELECT backend, model FROM calls WHERE task_id=? AND price_flag='tier_max' ORDER BY id DESC LIMIT 1",
                           (task_id,)).fetchone()
    if row is None or any(e["payload"].get("estimated") == row[0] for e in ctx.log.events(task_id, "budget.warning")):
        return
    from .github.notify import plain
    from .retries import notice

    ctx.log.append(task_id, "budget.warning", {"estimated": row[0], "model": plain(row[1], 80)})
    notice(ctx, task_id, "price", {"text": (
        f"{plain(row[1], 80)} has no known price, so its cost is an estimate at the highest known price. "
        f"Set input_cost_per_mtok and output_cost_per_mtok on the backend {row[0]} to use the real price (0 if it is free), and cache_read_per_mtok if cached tokens cost less")})


def check_after(ctx, task_id: str) -> None:
    _tell_estimated(ctx, task_id)
    spent, cap = _spent(ctx, task_id)
    if not cap * WARN_AT <= spent < cap or ctx.log.select(
            "1", f"WHERE type='budget.warning' AND json_extract(payload_json, '$.budget_usd')=? AND task_id IN ({_DOWN}"
            "SELECT id FROM run) LIMIT 1", (cap, run_root(ctx.conn, task_id))):
        return
    from .retries import notice

    ctx.log.append(task_id, "budget.warning", {"spent_usd": round(spent, 6), "budget_usd": cap})
    notice(ctx, task_id, "budget", {"text": f"{spent / cap:.0%} of the run budget is spent (${spent:.2f} of ${cap:.2f})"})
