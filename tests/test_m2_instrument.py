from __future__ import annotations

from agent.instrument.telemetry import compute_cost
from agent.kernel.types import TokenUsage


def test_cost_math():
    u = TokenUsage(
        input_tokens=1000, output_tokens=500, cache_read_tokens=10000,
        cache_write_tokens=0,
    )
    cfg = {
        "input_cost_per_mtok": 3.0,
        "output_cost_per_mtok": 15.0,
        "cache_read_per_mtok": 0.30,
        "cache_write_per_mtok": 3.75,
    }
    assert abs(compute_cost(u, cfg) - (0.003 + 0.0075 + 0.003)) < 1e-9


def test_four_token_types_are_priced_separately():
    cfg = {
        "input_cost_per_mtok": 5.0, "output_cost_per_mtok": 25.0,
        "cache_read_per_mtok": 0.5, "cache_write_per_mtok": 6.25,
    }
    cheap = compute_cost(TokenUsage(cache_read_tokens=1_000_000), cfg)
    dear = compute_cost(TokenUsage(output_tokens=1_000_000), cfg)
    assert cheap == 0.5 and dear == 25.0


def test_no_call_bypasses_telemetry(ctx, task, scripted):
    from agent.execute.loop import run_task

    scripted("cloud", '<action tool="list_dir">{"path": "work"}</action>',
             '<final>{"answer": "done"}</final>')
    run_task(ctx, task.id)

    spy_calls = sum(
        len(getattr(b, "calls", [])) for b in ctx.backends.values()
    )
    rows = ctx.conn.execute(
        "SELECT COUNT(*) FROM calls WHERE task_id=?", (task.id,)
    ).fetchone()[0]
    assert rows == spy_calls > 0


def test_zero_budget_means_free_backends_only_not_cannot_run(ctx):
    import pytest

    from agent.cost import BudgetStop, check_before
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract
    from conftest import record_call

    def run(usd):
        return create_task(ctx.conn, ctx.log, TaskContract(goal="g"), Budget(usd=usd, seconds=600)).id

    free = run(0.0)
    record_call(ctx.conn, free, "local", "step", TokenUsage(), 0.0, 1)
    check_before(ctx, free)
    record_call(ctx.conn, free, "cloud", "step", TokenUsage(), 0.0001, 1)
    with pytest.raises(BudgetStop):
        check_before(ctx, free)

    paid = run(0.50)
    record_call(ctx.conn, paid, "cloud", "step", TokenUsage(), 0.49, 1)
    check_before(ctx, paid)
    record_call(ctx.conn, paid, "cloud", "step", TokenUsage(), 0.01, 1)
    with pytest.raises(BudgetStop, match="0.50"):
        check_before(ctx, paid)

    timed = Budget(usd=0.0, seconds=10)
    timed.spent_seconds = 10
    assert timed.exhausted(), "the time limit still applies to free work"


def test_metrics_split_paid_and_free(ctx, task, scripted):
    from agent.execute.loop import run_task

    scripted("cloud", '<final>{"answer": "x"}</final>')
    run_task(ctx, task.id)
    m = ctx.telemetry.metrics(task.id)
    assert m.paid_tokens > 0
    assert m.cost_usd > 0
    assert m.free_tokens == 0
