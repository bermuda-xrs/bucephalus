from __future__ import annotations

import json

import pytest

from agent.execute.loop import run_task
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract
from agent.models.base import BackendError, Billing, NotLoggedIn, PlanLimit
from agent.security.origin import SCHEDULE


def _limited(ctx):
    b = ctx.backends["cloud"]
    b.cfg.kind = "claude_cli"

    def boom(prefix, tail):
        raise PlanLimit("5-hour limit reached")

    b._responder = boom  # noqa: SLF001
    return b


def _task(ctx, origin="local"):
    return create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]),
                       Budget(usd=5.0, seconds=600), origin=origin)


def _asks(ctx, tid):
    return [a for a in ctx.pending_approvals(tid) if a["tool"] == "plan_limit"]


def test_typed_errors_are_backend_errors():
    for e in (PlanLimit, Billing, NotLoggedIn):
        assert issubclass(e, BackendError)


def test_default_pauses_and_asks(ctx, workspace):
    _limited(ctx)
    t = _task(ctx)
    r = run_task(ctx, t.id)
    assert r.status == "paused"
    asks = _asks(ctx, t.id)
    previews = " ".join(a["preview"] for a in asks)
    assert r.approval_id == asks[0]["id"]
    assert "api backend review" in previews
    assert "local backend local" in previews and "local backend laptop" in previews
    assert "backend cloud" not in previews
    assert ctx.conn.execute("SELECT outcome FROM calls WHERE task_id=?", (t.id,)).fetchone()[0] == "plan_limit"


def test_choosing_a_backend_continues_there(ctx, workspace):
    _limited(ctx)
    t = _task(ctx)
    run_task(ctx, t.id)
    pick = next(a for a in _asks(ctx, t.id) if "review" in a["preview"])
    ctx.resolve_approval(pick["id"], True)
    r = run_task(ctx, t.id)
    assert r.status == "done", r
    assert _asks(ctx, t.id) == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE task_id=? AND backend='review' AND purpose='step'",
                            (t.id,)).fetchone()[0] >= 1
    sw = ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='backend.switched'",
                          (t.id,)).fetchall()
    assert len(sw) == 1 and json.loads(sw[0][0])["to"] == "review" and json.loads(sw[0][0])["how"] == "asked"


def test_asking_again_does_not_pile_up_questions(ctx, workspace):
    _limited(ctx)
    t = _task(ctx)
    run_task(ctx, t.id)
    n = len(_asks(ctx, t.id))
    ctx.resolve_approval(_asks(ctx, t.id)[0]["id"], False)
    assert run_task(ctx, t.id).status == "paused"
    assert len(_asks(ctx, t.id)) == n


def test_unattended_stays_paused_and_notifies_once(ctx, workspace):
    from agent.schedule import notifications, run_due

    _limited(ctx)
    t = _task(ctx, origin=SCHEDULE)
    first = run_due(ctx)
    assert first[0]["status"] == "paused" and first[0]["notification"]
    run_due(ctx)
    run_due(ctx)
    assert [n["task_id"] for n in notifications(ctx.conn)] == [t.id]
    assert ctx.conn.execute("SELECT status FROM tasks WHERE id=?", (t.id,)).fetchone()[0] == "paused"


def test_auto_continues_on_the_named_backend(ctx, workspace):
    _limited(ctx)
    ctx.config.cost.on_plan_limit = "auto:api:review"
    t = _task(ctx)
    r = run_task(ctx, t.id)
    assert r.status == "done", r
    assert _asks(ctx, t.id) == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND type='backend.switched'",
                            (t.id,)).fetchone()[0] == 1


def test_auto_local(ctx, workspace):
    _limited(ctx)
    ctx.config.cost.on_plan_limit = "auto:local:local"
    assert run_task(ctx, _task(ctx).id).status == "done"


@pytest.mark.parametrize("policy", ["auto:api:nope", "auto:local:review", "auto:api:local",
                                    "auto:cloud:review", "sometimes"])
def test_bad_policy_is_a_config_error(tmp_path, policy):
    from agent.config import config_from_raw

    raw = {"root": str(tmp_path), "autonomy": {"auto_review": False},
           "backends": {"cloud": {"kind": "anthropic", "model": "claude-opus-5-5"},
                        "review": {"kind": "anthropic", "model": "claude-sonnet-5-5"},
                        "local": {"kind": "ollama", "model": "qwen3:8b", "trust_tier": "local"}},
           "cost": {"on_plan_limit": policy}}
    with pytest.raises(ValueError):
        config_from_raw(raw)


def test_never_another_subscription(ctx):
    from agent.cost import validate_plan_limit

    ctx.config.backends["review"].kind = "claude_cli"
    ctx.config.cost.on_plan_limit = "auto:api:review"
    with pytest.raises(ValueError, match="subscription"):
        validate_plan_limit(ctx.config)


def test_good_policy_loads(tmp_path):
    from agent.config import config_from_raw

    raw = {"root": str(tmp_path), "autonomy": {"auto_review": False},
           "backends": {"cloud": {"kind": "anthropic", "model": "claude-opus-5-5"},
                        "local": {"kind": "ollama", "model": "qwen3:8b", "trust_tier": "local"}},
           "cost": {"on_plan_limit": "auto:local:local", "run_budget_usd": 40}}
    c = config_from_raw(raw)
    assert c.cost.run_budget_usd == 40


def test_status_shows_login_state_and_plan_only(ctx):
    from agent.control.panels import settings

    b = _limited(ctx)
    b.login_status = lambda: {"logged_in": True, "plan": "Pro", "email": "someone@example.com", "org": "x"}
    row = next(r for r in settings(ctx)["backends"] if r["name"] == "cloud")
    assert row["billing"] == "plan"
    assert row["login"] == {"logged_in": True, "plan": "Pro"}
    other = next(r for r in settings(ctx)["backends"] if r["name"] == "review")
    assert other["billing"] == "api" and "login" not in other


def test_keystore_secrets_never_reach_a_child_env(ctx, monkeypatch):
    from agent import keystore

    ctx.config.backends["cloud"].api_key_env = "SOME_PROVIDER_KEY"
    keystore.put("STORED_ONLY_KEY", "v1")
    env = {"PATH": "p", "SOME_PROVIDER_KEY": "s", "STORED_ONLY_KEY": "v1",
           ctx.config.channels.telegram.token_env: "t"}
    assert keystore.scrubbed(env, ctx.config) == {"PATH": "p"}
    assert keystore.scrubbed(env) == {"PATH": "p", "SOME_PROVIDER_KEY": "s",
                                      ctx.config.channels.telegram.token_env: "t"}
