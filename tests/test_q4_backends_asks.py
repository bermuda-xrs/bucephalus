from __future__ import annotations

import pytest

from agent.config import BackendConfig, CostConfig
from agent.kernel.tasks import create_task, load_task
from agent.kernel.types import Budget, TaskContract, TokenUsage
from agent.models.registry import build_backend
from agent.security.origin import GITHUB


def test_a_chatgpt_sign_in_is_its_own_backend_billed_as_plan():
    from agent import siwc
    from agent.models.chatgpt import ChatGPTBackend

    b = build_backend("gpt", BackendConfig(kind="openai", model="gpt-6.2-sol", auth="siwc", api_mode="responses"))
    assert isinstance(b, ChatGPTBackend) and b.cfg.billing == "plan"
    assert b.account == "ChatGPT" and b.login_command == "bucephalus login chatgpt"
    assert siwc.LOGIN.endswith(f"`{b.login_command}`, then try again")


def test_an_api_key_backend_has_no_account_and_bills_as_api():
    from agent.models.openai_compat import OpenAICompatibleBackend

    b = build_backend("o", BackendConfig(kind="openai", model="m", base_url="http://x/v1"))
    assert type(b) is OpenAICompatibleBackend and b.cfg.billing == "api"
    assert b.account is None and b.login() is None
    assert BackendConfig(kind="claude_cli", model="opus").billing == "plan"


def test_haiku_prices_a_long_prompt_at_the_long_rate():
    from agent.cost import Price, price

    p = price(BackendConfig(kind="anthropic", model="claude-haiku-5-5"))
    assert isinstance(p, Price) and p.long_over == 100_000
    assert p.of(TokenUsage(input_tokens=100_000, output_tokens=1_000_000)) == pytest.approx(0.01 + 0.5)
    assert p.of(TokenUsage(input_tokens=100_001)) == pytest.approx(5 * 100_001 * 0.10 / 1e6)
    with pytest.raises(AttributeError):
        p.input = 0.0  # type: ignore[misc]


def test_the_plan_limit_policy_is_parsed_once_at_load():
    assert CostConfig().switch_to is None
    assert CostConfig(on_plan_limit="auto:api:review").switch_to == "review"
    assert CostConfig(on_plan_limit="auto:local:my:box").switch_to == "my:box"


def _limited(ctx):
    from agent.models.base import PlanLimit

    b = ctx.backends["cloud"]
    b.cfg.kind = "claude_cli"
    b._responder = lambda prefix, tail: (_ for _ in ()).throw(PlanLimit("5-hour limit reached"))  # noqa: SLF001
    return b


def test_a_plan_limit_question_is_a_harness_ask_and_keeps_who_answered(ctx, workspace):
    from agent.execute.loop import run_task

    _limited(ctx)
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=5.0, seconds=600))
    r = run_task(ctx, t.id)
    rows = ctx.conn.execute("SELECT id, asker FROM approvals WHERE task_id=? AND tool='plan_limit'", (t.id,)).fetchall()
    assert rows and {a for _, a in rows} == {"harness"} and r.approval_id == rows[0][0]
    pick = next(i for i, _ in rows if "review" in ctx.conn.execute(
        "SELECT preview FROM approvals WHERE id=?", (i,)).fetchone()[0])
    ctx.resolve_approval(pick, True, by="dana")
    assert ctx.conn.execute("SELECT decided_by FROM approvals WHERE id=?", (pick,)).fetchone()[0] == "dana"
    assert run_task(ctx, t.id).status == "done"


def test_the_github_runner_leaves_a_models_own_push_approval_to_the_run_loop(ctx, monkeypatch):
    from agent.github import client, pr, runner

    pushed = []
    monkeypatch.setattr(runner, "pr_push", lambda *a, **k: pushed.append(k) or {"url": "u", "who": {}})
    monkeypatch.setattr(pr, "pr_push", lambda *a, **k: pushed.append(k) or {"url": "u", "who": {}})
    ctx.config.github.mode = "manual"
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="fix", artifact_scope=["work"]), Budget(usd=1.0, seconds=60),
                    origin=GITHUB)
    ctx.conn.execute("UPDATE tasks SET status='paused' WHERE id=?", (t.id,))
    aid = ctx.request_approval(load_task(ctx.conn, t.id), ctx.tools.get("pr_push"), {}, "the model asked", step=3)
    ctx.resolve_approval(aid, True)
    assert runner.run_pending(ctx, client.Gh()) == [] and pushed == []
    assert ctx.conn.execute("SELECT consumed_at, asker FROM approvals WHERE id=?", (aid,)).fetchone() == (None, "model")


def test_an_old_database_marks_its_open_harness_questions(tmp_path):
    import sqlite3

    from agent.kernel.db import connect, init_schema

    path = tmp_path / "old.db"
    conn = connect(path)
    init_schema(conn)
    conn.execute("ALTER TABLE approvals DROP COLUMN asker")
    conn.execute("ALTER TABLE approvals DROP COLUMN decided_by")
    conn.execute("INSERT INTO tasks(id, status, contract_json, budget_json, created_at, updated_at) "
                 "VALUES ('t1','done','{}','{}',0,0), ('t2','paused','{}','{}',0,0)")
    for aid, tid, tool in (("a1", "t1", "pr_push"), ("a2", "t2", "pr_push"), ("a3", "t2", "plan_limit")):
        conn.execute("INSERT INTO approvals(id, task_id, step_id, tool, args_json, preview, reason, status, created_at)"
                     " VALUES (?,?,?,?,'{}','p','r','pending',0)", (aid, tid, "0", tool))
    conn.close()
    conn = connect(path)
    init_schema(conn)
    assert dict(conn.execute("SELECT id, asker FROM approvals")) == {"a1": "harness", "a2": "model", "a3": "harness"}
    assert isinstance(conn, sqlite3.Connection)
