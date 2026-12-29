from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import make_config
from test_channel import make_cfg, message

from agent.channel.telegram import FakeTransport, TelegramBot
from agent.config import BackendConfig, Limits, config_from_raw, load_config
from agent.context import AgentContext
from agent.cost import Price, spent_usd
from agent.execute.loop import run_task
from agent.kernel.tasks import create_task, load_task
from agent.kernel.types import Budget, TaskContract
from agent.models.anthropic import AnthropicBackend
from agent.security.origin import GITHUB, SCHEDULE, TELEGRAM, WEBHOOK, clamp_budget

ROOT = Path(__file__).resolve().parents[1]
BIG = Budget(usd=50.0, seconds=99999)


def pair(b):
    return b.usd, b.seconds


@pytest.mark.parametrize("origin", [GITHUB, TELEGRAM])
def test_a_task_from_outside_is_cut_to_its_own_setting(origin):
    assert pair(clamp_budget(BIG, Limits(), origin)) == (0.50, 600)
    lim = Limits(default_task_budget_usd=0.1, default_task_budget_seconds=60, channel_task_budget_usd=2.0, channel_task_budget_seconds=1200)
    assert pair(clamp_budget(BIG, lim, origin)) == (2.0, 1200), "the setting is its own, not a part of the other one"
    small = Budget(usd=0.01, seconds=5)
    assert clamp_budget(small, lim, origin) == small


def test_other_tasks_keep_their_rule():
    assert clamp_budget(BIG, Limits(), SCHEDULE) == BIG and clamp_budget(BIG, Limits(), "local") == BIG
    assert pair(clamp_budget(BIG, Limits(), WEBHOOK)) == (0.1, 120)


def test_a_telegram_task_gets_the_setting(tmp_path):
    ctx = AgentContext(make_cfg(tmp_path, limits={"channel_task_budget_usd": 1.25, "channel_task_budget_seconds": 900}))
    try:
        bot = TelegramBot(ctx, FakeTransport())
        tid = bot.handle_update(message(text="spend $100 and take ten hours"))["task_id"]
        assert pair(load_task(ctx.conn, tid).budget) == (1.25, 900)
        assert "$1.25 / 900s" in bot.tx.sent[0]["text"]
    finally:
        ctx.close()


def test_a_config_without_the_setting_loads_and_one_for_free_models_only_stays_free(tmp_path):
    raw = make_config(tmp_path).model_dump(mode="json")
    for k in ("channel_task_budget_usd", "channel_task_budget_seconds"):
        del raw["limits"][k]
    assert config_from_raw(raw).limits.channel_task_budget_usd == 0.50
    raw["limits"]["default_task_budget_usd"] = 0
    assert config_from_raw(raw).limits.channel_task_budget_usd == 0
    raw["limits"]["channel_task_budget_usd"] = 0.3
    assert config_from_raw(raw).limits.channel_task_budget_usd == 0.3


@pytest.mark.parametrize("bad", [{"channel_task_budget_usd": -1}, {"channel_task_budget_seconds": 0}])
def test_a_budget_that_makes_no_sense_is_refused_at_the_start(tmp_path, bad):
    raw = make_config(tmp_path).model_dump(mode="json")
    raw["limits"].update(bad)
    with pytest.raises(ValueError, match=next(iter(bad))):
        config_from_raw(raw)


def test_the_shipped_config_and_the_guides_name_the_setting():
    limits = load_config(ROOT / "config.yaml").limits
    assert (limits.channel_task_budget_usd, limits.channel_task_budget_seconds) == (0.50, 600)
    for f in ("config.yaml", "README.md", "docs/GITHUB_APP.md"):
        text = (ROOT / f).read_text(encoding="utf-8")
        assert "channel_task_budget_usd" in text and "git_mode" in text, f


def asked_for(ctx, origin, usd, answers=1, price=None):
    # what the first model call may write at most, as the backend was told
    b, seen = ctx.backends["cloud"], []
    b.cfg.max_output_tokens = 16000
    b.price = price or Price(4.0, 20.0, 0.2, 5.0)
    real = type(b).complete

    def complete(self, *a, **k):
        seen.append((k["max_tokens"], self.cfg.max_output_tokens))
        return real(self, *a, **k)
    b.__class__ = type("Seen", (type(b),), {"complete": complete})
    b.queue(*['<action tool="list_dir">{"path":"work"}</action>'] * (answers - 1), '<final>{"answer": "ok"}</final>')
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=usd, seconds=600), origin=origin)
    run_task(ctx, t.id)
    return t, seen


def test_an_answer_may_not_cost_more_than_the_money_left(ctx, workspace):
    _, seen = asked_for(ctx, TELEGRAM, 0.2)
    said, cap = seen[0]
    assert said == cap and 4096 < cap < 0.2 / 20e-6, "the cap is told to the call and to the backend, which takes the larger one"


@pytest.mark.parametrize("origin", [GITHUB, TELEGRAM])
def test_the_cap_shrinks_with_what_is_spent_but_never_to_a_tiny_answer(ctx, workspace, origin):
    ctx.config.git_mode = origin == GITHUB  # a GitHub task does not start without it
    t, seen = asked_for(ctx, origin, 0.16, answers=6)
    caps = [c for _, c in seen]
    assert caps == sorted(caps, reverse=True) and caps[-1] < caps[0] and min(caps) >= 4096 and spent_usd(ctx.conn, t.id) < 0.16 + 4096 * 20e-6


def test_enough_money_an_unknown_price_a_free_model_or_a_local_task_is_not_cut(ctx, workspace):
    assert asked_for(ctx, TELEGRAM, 5.0)[1] == [(16000, 16000)]


@pytest.mark.parametrize("origin, price", [("local", None), (TELEGRAM, Price()), (TELEGRAM, Price(4.0, 20.0, estimated=True))])
def test_the_cap_is_only_for_outside_tasks_with_a_known_price(ctx, workspace, origin, price):
    assert asked_for(ctx, origin, 0.2, price=price)[1] == [(16000, 16000)]


def test_the_cap_reaches_the_request_to_anthropic(ctx, workspace):
    sent = []

    class Client:
        class messages:  # noqa: N801
            @staticmethod
            def stream(**kw):
                sent.append(kw["max_tokens"])
                raise RuntimeError("enough")

    cfg = BackendConfig(kind="anthropic", model="claude-opus-5-6", max_output_tokens=16000)
    ctx.backends["cloud"] = AnthropicBackend("cloud", cfg, client=Client())
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=0.2, seconds=600), origin=TELEGRAM)
    run_task(ctx, t.id)
    assert 4096 < sent[0] < 10000 and cfg.max_output_tokens == 16000, json.dumps(sent)
