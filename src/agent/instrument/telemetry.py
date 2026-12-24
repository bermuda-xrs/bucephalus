from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from ..kernel.events import EventLog
from ..kernel.types import TokenUsage


API_USD = "CASE WHEN billing='plan' THEN 0 ELSE cost_usd END"
PLAN_USD = "CASE WHEN billing='plan' THEN cost_usd ELSE 0 END"


def begin_call(conn: sqlite3.Connection, task_id: str, backend: str, purpose: str,
               escalated: bool = False, thinking: str = "unknown",
               model: str | None = None, est_input_tokens: int | None = None, billing: str = "api") -> int:
    cur = conn.execute(
        """INSERT INTO calls(task_id, backend, model, purpose, escalated, thinking,
                             est_input_tokens, created_at, billing)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (task_id, backend, model, purpose, int(escalated), thinking, est_input_tokens,
         time.time(), billing),
    )
    conn.commit()
    return cur.lastrowid


def complete_call(conn: sqlite3.Connection, call_id: int, usage: TokenUsage,
                  cost: float, wall_ms: int, model: str | None = None,
                  price_flag: str | None = None) -> None:
    conn.execute(
        """UPDATE calls SET input_tokens=?, output_tokens=?, cache_read_tokens=?,
                            cache_write_tokens=?, cost_usd=?, wall_ms=?,
                            outcome='returned', model=COALESCE(?, model), price_flag=?
           WHERE id=?""",
        (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
         usage.cache_write_tokens, cost, wall_ms, model, price_flag, call_id),
    )
    conn.commit()


def abort_call(conn: sqlite3.Connection, call_id: int, wall_ms: int, outcome: str, usage: TokenUsage | None = None,
               cost: float | None = None, price_flag: str | None = None) -> None:
    tokens = (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_write_tokens) if usage else (None,) * 4
    conn.execute("UPDATE calls SET wall_ms=?, outcome=?, input_tokens=?, output_tokens=?, cache_read_tokens=?, "
                 "cache_write_tokens=?, cost_usd=?, price_flag=? WHERE id=?",
                 (wall_ms, outcome, *tokens, cost, price_flag, call_id))
    conn.commit()


@dataclass
class TaskMetrics:
    task_id: str
    paid_tokens: int = 0
    free_tokens: int = 0
    cost_usd: float = 0.0
    cache_hit_ratio: float | None = None
    wall_ms: int = 0
    verifier_pass_rate: float = 0.0
    escalation_rate: float = 0.0
    delegation_count: int = 0
    n_refinements: int = 0
    n_calls: int = 0
    n_unreturned: int = 0

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "paid_tokens": self.paid_tokens,
            "free_tokens": self.free_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "cache_hit_ratio": (None if self.cache_hit_ratio is None
                                else round(self.cache_hit_ratio, 4)),
            "wall_ms": self.wall_ms,
            "verifier_pass_rate": round(self.verifier_pass_rate, 4),
            "escalation_rate": round(self.escalation_rate, 4),
            "delegation_count": self.delegation_count,
            "n_refinements": self.n_refinements,
            "n_calls": self.n_calls,
            "n_unreturned": self.n_unreturned,
        }


class Telemetry:
    CACHE_ALARM_THRESHOLD = 0.30

    def __init__(self, conn: sqlite3.Connection, cloud_backends: set[str],
                 cache_reporting_backends: set[str] | None = None):
        self.conn = conn
        self.cloud_backends = cloud_backends
        self.cache_reporting = cache_reporting_backends or set()

    def metrics(self, task_id: str) -> TaskMetrics:
        m = TaskMetrics(task_id=task_id)
        rows = self.conn.execute(
            f"""SELECT backend, input_tokens, output_tokens, cache_read_tokens,
                       cache_write_tokens, {API_USD}, wall_ms, escalated, outcome
                FROM calls WHERE task_id=?""",
            (task_id,),
        ).fetchall()
        cache_read = 0
        uncached = 0
        escalated = 0
        measurable = False
        for backend, ti, to, cr, cw, cost, wall, esc, outcome in rows:
            if outcome != "returned":
                m.n_unreturned += 1
            total = (ti or 0) + (to or 0) + (cr or 0) + (cw or 0)
            if backend in self.cloud_backends:
                m.paid_tokens += total
            else:
                m.free_tokens += total
            m.cost_usd += cost or 0.0
            m.wall_ms += wall or 0
            escalated += esc
            if backend in self.cache_reporting and outcome == "returned":
                measurable = True
                cache_read += cr or 0
                uncached += ti + (cw or 0)
        m.n_calls = len(rows)
        denom = cache_read + uncached
        m.cache_hit_ratio = (cache_read / denom) if (measurable and denom) else None
        m.escalation_rate = (escalated / len(rows)) if rows else 0.0

        attempts: list[bool] = []
        for e in EventLog(self.conn).events(task_id, "verify.attempted", "verify.passed", "verify.failed"):
            if e["type"] == "verify.attempted":
                attempts.append(False)
            elif attempts:  # the check and then the judge report on one attempt; the last word is its result
                attempts[-1] = e["type"] == "verify.passed"
        m.verifier_pass_rate = sum(attempts) / len(attempts) if attempts else 0.0
        m.delegation_count = self._count_events(task_id, "delegation.opened")
        m.n_refinements = max(0, len(attempts) - 1)
        return m

    def _count_events(self, task_id: str, etype: str) -> int:
        return EventLog(self.conn).count(task_id, etype)

    def cache_alarm(self, task_id: str) -> str | None:
        m = self.metrics(task_id)
        if (m.n_calls >= 3 and m.cache_hit_ratio is not None
                and m.cache_hit_ratio < self.CACHE_ALARM_THRESHOLD):
            return (
                f"cache_hit_ratio={m.cache_hit_ratio:.2f} below "
                f"{self.CACHE_ALARM_THRESHOLD}: something is mutating the stable prefix"
            )
        return None

    def median_output_tokens(self, backend: str, purpose: str) -> float | None:
        # the upper median, read off the index: routing asks this on every decision, the table only grows
        row = self.conn.execute(
            """SELECT output_tokens FROM calls
               WHERE backend=? AND purpose=? AND outcome='returned'
               ORDER BY output_tokens LIMIT 1 OFFSET
               (SELECT COUNT(*) / 2 FROM calls WHERE backend=? AND purpose=? AND outcome='returned')""",
            (backend, purpose, backend, purpose),
        ).fetchone()
        return float(row[0]) if row else None

    def observed_tokens_per_sec(self, backend: str, purpose: str | None = None) -> float | None:
        for where, args in (
            ("AND purpose=?", (backend, purpose)) if purpose else ("", (backend,)),
            ("", (backend,)),
        ):
            row = self.conn.execute(
                f"SELECT COALESCE(SUM(output_tokens),0), COALESCE(SUM(wall_ms),0) "  # noqa: S608
                f"FROM calls WHERE backend=? AND outcome='returned' {where}",
                args,
            ).fetchone()
            tokens, wall_ms = row[0] or 0, row[1] or 0
            if tokens > 0 and wall_ms > 0:
                return tokens / (wall_ms / 1000.0)
        return None
