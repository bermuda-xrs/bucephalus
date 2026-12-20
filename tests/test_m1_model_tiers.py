from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from agent.config import BackendConfig
from agent.cost import price
from agent.kernel.types import TokenUsage
from agent.models import tiers
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError
from test_anthropic_streaming import FakeMessages, FakeStream


def caps(adaptive=True, enabled=False, levels=("low", "medium", "high", "xhigh", "max")):
    effort = {lv: NS(supported=lv in levels) for lv in ("low", "medium", "high", "xhigh", "max")}
    return NS(thinking=NS(supported=True, types=NS(adaptive=NS(supported=adaptive), enabled=NS(supported=enabled))),
              effort=NS(supported=bool(levels), **effort))


def info(id_, created, **kw):
    return NS(id=id_, created_at=created, capabilities=caps(**kw))


LISTING = [
    info("claude-opus-5", "2026-03-01"), info("claude-opus-5-5", "2026-10-01"),
    info("claude-sonnet-5-5", "2026-10-15"), info("claude-sonnet-5", "2026-04-01"),
    info("claude-haiku-5-5", "2026-09-01"), info("claude-fable-5-2", "2026-11-01"),
    info("claude-mythos-5-2", "2026-11-01"), info("claude-opus-4-8", "2026-01-01"),
]


class FakeModels:
    def __init__(self, listing=LISTING, fail=None):
        self.listing, self.fail, self.calls = listing, fail, 0

    def list(self):
        self.calls += 1
        if self.fail:
            raise self.fail
        return iter(self.listing)


def final(model):
    return NS(content=[NS(type="text", text="ok")], stop_reason="end_turn", stop_details=None, model=model,
              usage=NS(input_tokens=10, output_tokens=2, cache_read_input_tokens=0, cache_creation_input_tokens=0))


def backend(model, listing=LISTING, fail=None, served=None, **cfg):
    client = NS(models=FakeModels(listing, fail), messages=None)
    b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model=model, **cfg), client=client)
    client.messages = FakeMessages(Served(b, served))
    return b, client


class Served(FakeStream):
    def __init__(self, b, served):
        super().__init__(["ok"], None)
        self.b, self.served = b, served

    def get_final_message(self):
        return final(self.served or self.b.model)


@pytest.fixture(autouse=True)
def _fresh_cache():
    tiers.forget()
    yield
    tiers.forget()


@pytest.mark.parametrize("tier,want", [("opus", "claude-opus-5-5"), ("sonnet", "claude-sonnet-5-5"),
                                       ("haiku", "claude-haiku-5-5"), ("fable", "claude-fable-5-2")])
def test_a_tier_resolves_to_the_newest_model_of_that_tier(tier, want):
    b, _ = backend(tier)
    assert b.model == want


def test_resolution_is_cached_for_the_process():
    b, client = backend("opus")
    b.model, b.model
    other, other_client = backend("opus")
    assert other.model == "claude-opus-5-5"
    assert client.models.calls + other_client.models.calls == 1


def test_an_explicit_id_pins_and_never_asks_the_models_api():
    b, client = backend("claude-opus-5")
    b.complete("P", "t")
    assert b.model == "claude-opus-5" and client.models.calls == 0
    assert client.messages.kwargs["model"] == "claude-opus-5"


def test_the_request_names_the_resolved_id_not_the_tier():
    b, client = backend("sonnet")
    resp = b.complete("P", "t")
    assert client.messages.kwargs["model"] == "claude-sonnet-5-5"
    assert resp.raw["model"] == "claude-sonnet-5-5"


def test_a_failed_resolution_names_the_tier_and_guesses_nothing():
    b, client = backend("opus", fail=RuntimeError("no credentials"))
    with pytest.raises(BackendError, match="'opus'") as e:
        b.complete("P", "t")
    assert "no credentials" in str(e.value)
    assert client.messages.kwargs is None, "no request goes out under a guessed model"


def test_a_tier_with_no_listed_model_is_an_error_not_a_guess():
    b, _ = backend("haiku", listing=[info("claude-opus-5-5", "2026-10-01")])
    with pytest.raises(BackendError, match="'haiku'"):
        b.model  # noqa: B018


def test_a_tier_never_matches_a_lookalike_family():
    b, _ = backend("opus", listing=[info("claude-opus-5-5", "2026-10-01"), info("claude-opusx-9", "2027-01-01")])
    assert b.model == "claude-opus-5-5"


@pytest.mark.parametrize("model,i,o", [("claude-opus-5-5", 4.0, 20.0), ("claude-sonnet-5-5", 2.0, 10.0),
                                       ("claude-haiku-5-5", 0.10, 0.50), ("claude-fable-5-2", 8.0, 40.0),
                                       ("claude-opus-5", 5.0, 25.0), ("claude-sonnet-4-6", 3.0, 15.0),
                                       ("claude-haiku-4-5-20251001", 1.0, 5.0)])
def test_the_price_table_is_keyed_by_exact_id(model, i, o):
    p = price(BackendConfig(kind="anthropic", model=model))
    assert (p.input, p.output, p.estimated) == (i, o, False)


def test_an_unlisted_id_is_charged_at_its_tiers_highest_price_and_flagged():
    p = price(BackendConfig(kind="anthropic", model="claude-opus-6"))
    assert (p.input, p.output, p.estimated) == (5.0, 25.0, True)
    assert price(BackendConfig(kind="anthropic", model="claude-fable-6")).input == 10.0
    assert price(BackendConfig(kind="anthropic", model="claude-sonnet-6")).output == 15.0


def test_a_tier_name_prices_as_the_newest_listed_model_of_the_tier():
    p = price(BackendConfig(kind="claude_cli", model="opus"))
    assert (p.input, p.estimated) == (4.0, False)


def test_a_resolved_unlisted_model_prices_at_the_tier_maximum():
    b, _ = backend("opus", listing=[info("claude-opus-6", "2027-06-01")])
    b.complete("P", "t")
    assert b.price.estimated and b.price.input == 5.0
    assert b.price.of(TokenUsage(input_tokens=1_000_000)) == pytest.approx(5.0)


def body(model, **cfg):
    b, client = backend(model, **cfg)
    b.complete("P", "t", tools=[{"name": "read_file", "input_schema": {"type": "object"}}])
    return client.messages.kwargs


@pytest.mark.parametrize("model", ["opus", "sonnet", "claude-opus-5-5", "claude-sonnet-5-5"])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
@pytest.mark.parametrize("thinking", ["adaptive", "disabled"])
def test_the_body_is_valid_for_opus_and_sonnet_5_5(model, effort, thinking):
    kw = body(model, effort=effort, thinking=thinking, accepts_temperature=False)
    assert kw["output_config"]["effort"] == effort, "set explicitly: opus 5.5 would default to medium"
    assert kw.get("tool_choice", {"type": "auto"})["type"] == "auto"
    assert kw.get("thinking", {"type": "adaptive"}) == {"type": "adaptive"}
    assert "temperature" not in kw and "budget_tokens" not in str(kw)


def test_disabled_thinking_still_reaches_a_model_that_accepts_it():
    assert body("claude-opus-5", effort="high", thinking="disabled")["thinking"] == {"type": "disabled"}
    assert "thinking" not in body("claude-opus-5", effort="max", thinking="disabled")


def test_adaptive_thinking_is_left_out_where_the_models_api_says_it_is_unsupported():
    old = [info("claude-haiku-4-5", "2025-10-01", adaptive=False, enabled=True, levels=())]
    kw = body("haiku", listing=old, thinking="adaptive")
    assert "thinking" not in kw and "output_config" not in kw


def test_an_effort_level_the_models_api_rules_out_is_refused_by_name():
    listing = [info("claude-opus-5-5", "2026-10-01", levels=("low", "medium", "high"))]
    b, client = backend("opus", listing=listing, effort="max")
    with pytest.raises(BackendError, match="max"):
        b.complete("P", "t")
    assert client.messages.kwargs is None


def test_the_call_record_holds_the_exact_id_and_the_price_flag(ctx, workspace):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    b, _ = backend("opus", listing=[info("claude-opus-6", "2027-06-01")])
    ctx.backends["cloud"] = b
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=5, seconds=60))
    ctx.call_model(t, "cloud", "step", prefix="P", tail="t")
    ctx.call_model(t, "cloud", "step", prefix="P", tail="t")
    rows = ctx.conn.execute("SELECT model, price_flag, cost_usd FROM calls").fetchall()
    assert [r[:2] for r in rows] == [("claude-opus-6", "tier_max")] * 2
    assert rows[0][2] == pytest.approx((10 * 5.0 + 2 * 25.0) / 1e6)
    seen = [e for e in ctx.log.events(t.id) if e["type"] == "model.resolved"]
    assert len(seen) == 1 and seen[0]["payload"] == {"backend": "cloud", "tier": "opus", "model": "claude-opus-6"}
