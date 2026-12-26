from __future__ import annotations

import pytest

from agent.config import BackendConfig
from agent.cost import Price, price, run_ledger, spent_usd
from agent.execute.loop import run_task
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract, TokenUsage
from conftest import record_call


def _task(ctx, parent=None, usd=50.0):
    return create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]),
                       Budget(usd=usd, seconds=600), parent_id=parent)


def _call(ctx, task, n):
    return ctx.call_model(task, "cloud", "step", prefix=f"p{n} " * 50, tail=f"t{n}")


def test_totals_per_run_and_per_item(ctx, workspace):
    root = _task(ctx)
    child = _task(ctx, parent=root.id)
    for i in range(2):
        _call(ctx, root, i)
    for i in range(3):
        _call(ctx, child, 10 + i)
    led = run_ledger(ctx.conn, child.id)
    assert led["run_id"] == root.id
    rows = ctx.conn.execute("SELECT task_id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                            "cost_usd FROM calls").fetchall()
    assert led["calls"] == 5
    assert led["input_tokens"] == sum(r[1] for r in rows)
    assert led["output_tokens"] == sum(r[2] for r in rows)
    assert led["cache_read_tokens"] == sum(r[3] for r in rows)
    assert led["cache_write_tokens"] == sum(r[4] for r in rows)
    assert led["api_usd"] == pytest.approx(sum(r[5] for r in rows))
    assert led["plan_usd"] == 0
    assert led["items"][child.id]["calls"] == 3
    assert led["items"][root.id]["api_usd"] == pytest.approx(sum(r[5] for r in rows if r[0] == root.id))


def test_cache_read_discount_from_the_price_table():
    v = price(BackendConfig(kind="anthropic", model="claude-opus-5-5"))
    full = v.of(TokenUsage(input_tokens=1_000_000))
    cached = v.of(TokenUsage(cache_read_tokens=1_000_000))
    assert full == pytest.approx(4.0)
    assert cached == pytest.approx(0.2)
    assert v.of(TokenUsage(cache_write_tokens=1_000_000)) == pytest.approx(5.0)


def test_config_prices_win_over_the_table():
    assert price(BackendConfig(kind="anthropic", model="claude-opus-5-5", input_cost_per_mtok=9.0)).input == 9.0


def test_unknown_model_costs_nothing_rather_than_guessing():
    assert price(BackendConfig(kind="ollama", model="qwen3:8b")) == Price()


def test_the_run_cap_is_the_root_budget_under_the_config_ceiling_and_a_spec_line_is_not_read(ctx, workspace):
    from agent.cost import BudgetStop, check_before

    root = _task(ctx, usd=250.0)
    child = _task(ctx, parent=root.id, usd=1000.0)
    spec = ctx.config.resolve_state("runs") / root.id / "spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("# spec\n\nbudget_usd: 1000\n", encoding="utf-8")
    record_call(ctx.conn, child.id, "cloud", "step", TokenUsage(), 150.0, 1)
    with pytest.raises(BudgetStop, match="100.00"):
        check_before(ctx, child.id)
    ctx.config.cost.run_budget_usd = 1000.0
    check_before(ctx, child.id)
    record_call(ctx.conn, root.id, "cloud", "step", TokenUsage(), 100.0, 1)
    with pytest.raises(BudgetStop, match="250.00"):
        check_before(ctx, child.id)


def test_hard_stop_at_100_percent_of_the_run_budget(ctx, workspace, scripted):
    ctx.config.cost.run_budget_usd = 0.0001
    t = _task(ctx, usd=50.0)
    scripted("cloud", *['<action tool="list_dir">{"path": "work"}</action>'] * 6)
    r = run_task(ctx, t.id)
    assert r.status == "budget_exhausted"
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE task_id=? AND purpose='step'",
                            (t.id,)).fetchone()[0] == 1
    assert ctx.conn.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND type='budget.stopped'",
                            (t.id,)).fetchone()[0] == 1


def test_warning_at_80_percent_once(ctx, workspace):
    from agent.tokens import count_tokens

    b = ctx.backends["cloud"]
    b._responder = lambda p, t: "xxxx"  # noqa: SLF001
    b.price = Price(output=1e6)
    n = count_tokens("xxxx")
    ctx.config.cost.run_budget_usd = n * 2 / 0.9
    t = _task(ctx)
    warn = "SELECT COUNT(*) FROM events WHERE task_id=? AND type='budget.warning'"
    _call(ctx, t, 1)
    assert ctx.conn.execute(warn, (t.id,)).fetchone()[0] == 0
    _call(ctx, t, 2)
    assert ctx.conn.execute(warn, (t.id,)).fetchone()[0] == 1
    _call(ctx, t, 3)
    assert ctx.conn.execute(warn, (t.id,)).fetchone()[0] == 1


def test_plan_billing_is_recorded_but_not_counted(ctx, workspace):
    ctx.backends["cloud"].cfg.kind = "claude_cli"
    ctx.config.cost.run_budget_usd = 0.0000001
    t = _task(ctx)
    for i in range(3):
        _call(ctx, t, i)
    assert {r[0] for r in ctx.conn.execute("SELECT billing FROM calls")} == {"plan"}
    led = run_ledger(ctx.conn, t.id)
    assert led["plan_usd"] > 0 and led["api_usd"] == 0
    assert spent_usd(ctx.conn, t.id) == 0


def test_analytics_and_metrics_show_cache_hit_and_keep_plan_out_of_spend(ctx, workspace):
    from agent.control.analytics import usage

    t = _task(ctx)
    for _ in range(3):
        ctx.call_model(t, "cloud", "step", prefix="same " * 80, tail="x")
    tot = usage(ctx.conn, 7)["totals"]
    assert 0 < tot["cache_hit_rate"] < 1
    assert tot["plan_usd"] == 0
    ctx.backends["cloud"].cfg.kind = "claude_cli"
    before = tot["cost_usd"]
    ctx.call_model(t, "cloud", "step", prefix="other " * 80, tail="x")
    tot = usage(ctx.conn, 7)["totals"]
    assert tot["cost_usd"] == pytest.approx(before)
    assert tot["plan_usd"] > 0
    assert ctx.telemetry.metrics(t.id).cost_usd == pytest.approx(before)


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "haiku"])
def test_haiku_5_5_prompts_over_100k_cost_five_times_more(model):
    v = price(BackendConfig(kind="anthropic", model=model))
    assert v.of(TokenUsage(input_tokens=100_000, output_tokens=1_000_000)) == pytest.approx(0.01 + 0.5)
    long = TokenUsage(input_tokens=50_000, cache_read_tokens=60_000, output_tokens=1_000_000)
    assert v.of(long) == pytest.approx(5 * (0.005 + 0.0006 + 0.5))


def test_other_models_have_no_long_prompt_rate():
    v = price(BackendConfig(kind="anthropic", model="claude-opus-5-5"))
    assert v.of(TokenUsage(input_tokens=500_000)) == pytest.approx(2.0)


def test_two_board_children_together_cannot_spend_past_the_run_cap(ctx, workspace):
    from agent.plan import board
    from agent.plan.planner import approve_plan
    from agent.plan.types import Plan, PlanStep
    from agent.tokens import count_tokens

    act = '<action tool="list_dir">{"path": "work"}</action>'
    b = ctx.backends["cloud"]
    b._responder = lambda p, t: act  # noqa: SLF001
    b.price = Price(output=1e6)
    each = count_tokens(act)
    cap = each * 2.5
    root = _task(ctx, usd=cap)
    plan = Plan(objective="two things", steps=[
        PlanStep(id=str(i), intent=f"item {i}", success_criterion="always_pass", artifact_scope=[f"work/{i}"])
        for i in (1, 2)]).seal()
    board.write_board(ctx, root, plan)
    approve_plan(ctx, root, plan)
    children = [create_task(ctx.conn, ctx.log, TaskContract(goal=f"item {i.id}", artifact_scope=["work"]),
                            Budget(usd=cap, seconds=600), parent_id=root.id, task_id=i.child)
                for i in (board.claim(ctx, root.id, plan), board.claim(ctx, root.id, plan))]
    for c in children:
        run_task(ctx, c.id)
    assert run_ledger(ctx.conn, root.id)["api_usd"] <= cap + each


@pytest.mark.parametrize("own, want", [
    ({"input_cost_per_mtok": 2.0, "output_cost_per_mtok": 8.0}, 2.0 + 2.5),
    ({"input_cost_per_mtok": 2.0, "output_cost_per_mtok": 8.0, "cache_read_per_mtok": 0.2, "cache_write_per_mtok": 0.0}, 0.2),
    ({"input_cost_per_mtok": 0.0, "output_cost_per_mtok": 0.0}, 0.0)])
def test_cached_tokens_are_never_free_by_accident(own, want):
    from agent.config import BackendConfig
    from agent.cost import price
    from agent.models.base import TokenUsage

    used = TokenUsage(input_tokens=0, output_tokens=0, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)
    assert price(BackendConfig(kind="openai", model="x-1", **own)).of(used) == pytest.approx(want)


def _steps(conn, ask) -> int:
    n = [0]

    def count():
        n[0] += 1

    conn.set_progress_handler(count, 1)
    try:
        ask()
    finally:
        conn.set_progress_handler(None, 0)
    return n[0]


@pytest.mark.parametrize("ask", [spent_usd, run_ledger])
def test_the_cost_of_a_run_is_found_without_reading_the_other_tasks(ctx, ask):
    root = _task(ctx)
    child = _task(ctx, parent=root.id)
    for t in (root, child):
        record_call(ctx.conn, t.id, "cloud", "step", TokenUsage(input_tokens=5), 0.5, 10)
    few, answer = _steps(ctx.conn, lambda: ask(ctx.conn, root.id)), ask(ctx.conn, root.id)
    for _ in range(60):
        record_call(ctx.conn, _task(ctx).id, "cloud", "step", TokenUsage(input_tokens=5), 0.5, 10)
    many = _steps(ctx.conn, lambda: ask(ctx.conn, root.id))
    assert ask(ctx.conn, root.id) == answer
    assert many <= few * 1.2, (few, many)


def test_an_existing_database_gets_the_faster_way_too(tmp_path):
    from agent.kernel.db import open_db

    old = open_db(tmp_path / "old.db")
    for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql LIKE '%tasks(parent_id)%'").fetchall():
        old.execute(f"DROP INDEX {name}")
    old.close()
    new = open_db(tmp_path / "old.db")
    plan = " ".join(r[3] for r in new.execute("EXPLAIN QUERY PLAN SELECT id FROM tasks WHERE parent_id = 'x'"))
    new.close()
    assert plan.startswith("SEARCH"), plan
