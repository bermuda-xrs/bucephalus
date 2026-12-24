from __future__ import annotations

import json
from types import SimpleNamespace as NS

import httpx
import pytest

from agent import retries
from agent.config import BackendConfig
from agent.cost import BudgetStop
from agent.models import stall, tiers
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError, Billing, Retryable
from agent.models.openai_compat import OpenAICompatibleBackend
from agent.tokens import count_tokens
from fake_model_server import claude_reply, said, serving, sse
from test_anthropic_streaming import FakeMessages, FakeStream, final

USED = {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}
TOOLS = [{"name": "read_file", "description": "read", "input_schema": {"type": "object"}}]
WORDS = "one two three four five six seven eight nine ten"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    tiers.forget()
    stall.reset_rates()
    stall.reset_injection_counter()
    monkeypatch.setattr(retries, "wait_s", lambda n, after: 0.0)
    yield
    tiers.forget()
    stall.reset_rates()


def openai(url, **cfg):
    return OpenAICompatibleBackend("cloud", BackendConfig(**{
        "kind": "openai", "model": "m", "base_url": url + "/v1", "input_cost_per_mtok": 10.0,
        "output_cost_per_mtok": 100.0, **cfg}))


NATIVE = {"trust_tier": "local", "tool_call_mode": "native"}


def rows(ctx, task):
    return ctx.conn.execute("SELECT outcome, input_tokens, output_tokens, cost_usd, price_flag FROM calls WHERE task_id=? "
                            "ORDER BY id", (task.id,)).fetchall()


def ask(ctx, task, b, **kw):
    return ctx.call_model(task, b, "step", prefix="p", tail="q", **kw)


# ---- M3: a failed call that was billed is counted, once

def test_a_refused_claude_call_is_counted_with_its_reported_tokens(ctx, task):
    client = NS(messages=FakeMessages(FakeStream([], final("", stop="refusal"))))
    b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"), client=client)
    with pytest.raises(BackendError, match="declined"):
        ask(ctx, task, b)
    assert rows(ctx, task) == [("error", 120, 5, pytest.approx((120 * 5 + 5 * 25 + 100 * 0.5) / 1e6), None)]
    [e] = [e for e in ctx.log.events(task.id, "task.budget_spent") if "usd" in e["payload"]]
    assert e["payload"]["usd"] > 0


@pytest.mark.parametrize("lines", [sse(said(refusal="no"), said(finish="stop"), USED), sse(said(finish="content_filter"), USED)],
                         ids=["refusal", "filter"])
def test_a_refused_openai_call_is_counted_with_its_reported_tokens(ctx, task, lines):
    with serving(*lines) as (url, _), pytest.raises(BackendError, match="declined"):
        ask(ctx, task, openai(url))
    assert rows(ctx, task) == [("error", 1000, 200, pytest.approx(0.03), None)]


def test_a_refused_responses_call_is_counted_with_its_reported_tokens(ctx, task):
    done = {"type": "response.completed", "response": {
        "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
        "usage": {"input_tokens": 1000, "output_tokens": 200}}}
    with serving(*sse(done, done=False)) as (url, _), pytest.raises(BackendError, match="declined"):
        ask(ctx, task, openai(url, api_mode="responses"))
    assert rows(ctx, task) == [("error", 1000, 200, pytest.approx(0.03), None)]


def test_an_answer_cut_at_the_limit_is_counted(ctx, task):
    with serving(*sse(said("half"), said(finish="length"), USED)) as (url, _), pytest.raises(BackendError, match="output limit"):
        ask(ctx, task, openai(url, **NATIVE), tools=TOOLS)
    assert rows(ctx, task) == [("error", 1000, 200, pytest.approx(0.03), None)]


def test_an_answer_that_was_dropped_is_counted_as_an_estimate(ctx, task):
    with serving(*sse(said(WORDS), done=False), cut=True) as (url, _), pytest.raises(BackendError):
        ask(ctx, task, openai(url))
    [(outcome, i, o, usd, flag)] = rows(ctx, task)
    assert (outcome, i, o, flag) == ("error", count_tokens("p") + count_tokens("q"), count_tokens(WORDS), "tokens_estimated")
    assert usd == pytest.approx((i * 10 + o * 100) / 1e6)


def test_a_claude_answer_that_fell_silent_uses_the_input_claude_reported(ctx, task, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    with serving(*claude_reply(WORDS)[:9], hang=True) as (url, _):
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"))
        b._client = b.client.with_options(base_url=url, timeout=1.0)  # noqa: SLF001
        with pytest.raises(stall.ModelStall):
            ask(ctx, task, b)
    assert [r[:3] + r[4:] for r in rows(ctx, task)] == [("stalled", 3, count_tokens(WORDS), "tokens_estimated")]


class Raises:
    def __init__(self, error):
        self.error = error

    def stream(self, *a, **kw):
        raise self.error


@pytest.mark.parametrize("error, counted", [(httpx.ReadTimeout("silent"), True), (httpx.ConnectTimeout("no host"), False),
                                            (httpx.ConnectError("refused"), False)], ids=["silent", "timeout", "refused"])
def test_only_a_request_that_was_sent_can_have_cost_anything(ctx, task, error, counted):
    ctx.config.limits.max_retries = 0
    b = openai("http://127.0.0.1:9")
    b._client = Raises(error)  # noqa: SLF001
    with pytest.raises(BackendError):
        ask(ctx, task, b)
    [(_, i, o, usd, _)] = rows(ctx, task)
    assert (i is not None, usd is not None, o) == ((True, True, 0) if counted else (False, False, None))


@pytest.mark.parametrize("status, body, error", [(429, {"code": "insufficient_quota"}, Billing), (400, {"code": "bad"}, BackendError)])
def test_a_request_the_server_turned_down_costs_nothing(ctx, task, status, body, error):
    with serving(first=[(status, {}, json.dumps({"error": body}))]) as (url, _), pytest.raises(error):
        ask(ctx, task, openai(url))
    assert [r[1:4] for r in rows(ctx, task)] == [(None, None, None)]


def test_a_retried_call_is_counted_once_per_request(ctx, task):
    empty = "".join(x + "\n" for x in sse(said("", finish="stop"), USED))
    answer = sse(said(tool_calls=[{"index": 0, "function": {"name": "read_file", "arguments": "{}"}}]), said(finish="tool_calls"), USED)
    with serving(*answer, first=[(200, {"content-type": "text/event-stream"}, empty)]) as (url, seen):
        ask(ctx, task, openai(url, **NATIVE), tools=TOOLS)
    assert len(seen) == 2
    assert [r[:3] for r in rows(ctx, task)] == [("error", 1000, 200), ("returned", 1000, 200)]
    spent = [e["payload"]["usd"] for e in ctx.log.events(task.id, "task.budget_spent") if "usd" in e["payload"]]
    assert spent == [pytest.approx(0.03)] * 2


def test_a_refusal_by_the_claude_program_is_counted_for_the_plan(ctx, task, tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    from agent.models.claude_cli import ClaudeCliBackend
    from test_claude_cli import assistant, result

    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(tmp_path))
    (tmp_path / "script.jsonl").write_text("\n".join(map(json.dumps, [assistant(stop="refusal"), result(stop_reason="refusal")])), encoding="utf-8")
    fake = [sys.executable, str(Path(__file__).parent / "fixtures" / "fake_claude.py")]
    with pytest.raises(BackendError, match="declined"):
        ask(ctx, task, ClaudeCliBackend("plan", BackendConfig(kind="claude_cli", model="opus", command=fake)))
    assert rows(ctx, task)[0][:3] == ("error", 10, 5)
    assert not [e for e in ctx.log.events(task.id, "task.budget_spent") if "usd" in e["payload"]]


@pytest.mark.parametrize("last, error", [(("session.error", {"error_type": "model", "message": "boom", "status_code": 500}), BackendError),
                                         (("session.idle", {}), stall.ModelStall)], ids=["error", "timeout"])
def test_a_failed_copilot_turn_is_counted_with_its_reported_tokens(ctx, task, last, error):
    from test_copilot import FakeSdk, backend, ev, usage

    sdk = FakeSdk(usage(), ev(last[0], **last[1]), send_error=TimeoutError("no answer"))
    with pytest.raises(error):
        ask(ctx, task, backend(sdk))
    assert rows(ctx, task)[0][1:3] == (12, 3)


def test_a_refusal_by_the_grok_program_is_counted_with_its_reported_tokens(ctx, task, tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    from agent.models.grok_cli import GrokCliBackend
    from test_grok_cli import end

    monkeypatch.setenv("FAKE_GROK_DIR", str(tmp_path))
    (tmp_path / "script.jsonl").write_text(json.dumps(end(stopReason="refusal")), encoding="utf-8")
    fake = [sys.executable, str(Path(__file__).parent / "fixtures" / "fake_grok.py")]
    with pytest.raises(BackendError, match="declined"):
        ask(ctx, task, GrokCliBackend("grok", BackendConfig(kind="grok_cli", command=fake)))
    assert rows(ctx, task)[0][1:3] == (10, 5)


def test_failed_calls_use_up_the_run_budget(ctx, task):
    refusal = sse(said(refusal="no"), said(finish="stop"), USED)
    with serving(*refusal) as (url, seen):
        b = openai(url, input_cost_per_mtok=2000.0)
        with pytest.raises(BackendError, match="declined"):
            ask(ctx, task, b)
        with pytest.raises(BudgetStop):
            ask(ctx, task, b)
    assert len(seen) == 1


def test_a_failed_call_does_not_change_what_the_router_and_the_cache_figure_know(ctx, task):
    from agent.kernel.types import TokenUsage
    from conftest import record_call

    record_call(ctx.conn, task.id, "cloud", "step", TokenUsage(input_tokens=10, output_tokens=100, cache_read_tokens=90), 0.0, 1000)
    before = ctx.telemetry.metrics(task.id).cache_hit_ratio
    with serving(*sse(said(refusal="no"), said(finish="stop"), USED)) as (url, _), pytest.raises(BackendError):
        ask(ctx, task, openai(url))
    m = ctx.telemetry.metrics(task.id)
    assert ctx.telemetry.median_output_tokens("cloud", "step") == 100.0
    assert ctx.telemetry.observed_tokens_per_sec("cloud", "step") == 100.0
    assert (m.cache_hit_ratio, m.n_calls, m.n_unreturned) == (before, 2, 1)


def test_an_estimated_token_count_is_not_reported_as_an_unknown_price(ctx, task):
    with serving(*sse(said(WORDS), done=False), cut=True) as (url, _), pytest.raises(BackendError):
        ask(ctx, task, openai(url))
    assert ctx.conn.execute("SELECT COUNT(*) FROM notifications WHERE kind='price'").fetchone()[0] == 0


# ---- Z40: a busy OpenAI-style server is asked again

def busy(status, code=None, **headers):
    return status, headers, json.dumps({"error": {"message": "busy", "code": code}})


@pytest.mark.parametrize("status", [408, 409, 429, 500, 503, 529])
@pytest.mark.parametrize("mode", ["chat_completions", "responses"])
def test_a_busy_server_is_asked_again_and_the_user_is_told(ctx, task, status, mode):
    lines = sse(said("ok"), said(finish="stop")) if mode == "chat_completions" else sse(
        {"type": "response.output_text.delta", "delta": "ok"}, {"type": "response.completed", "response": {}}, done=False)
    with serving(*lines, first=[busy(status)]) as (url, seen):
        assert ask(ctx, task, openai(url, api_mode=mode)).text == "ok"
    assert len(seen) == 2
    [n] = [json.loads(r[0]) for r in ctx.conn.execute("SELECT detail_json FROM notifications WHERE kind='retry'")]
    assert (n["retry"], n["max"], n["stopped"]) == (1, 3, False) and str(status) in n["text"]


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_a_server_that_stays_busy_is_asked_as_often_as_the_limit_allows(ctx, task, limit):
    ctx.config.limits.max_retries = limit
    with serving(first=[busy(503)] * 9) as (url, seen), pytest.raises(Retryable):
        ask(ctx, task, openai(url))
    assert len(seen) == limit + 1


@pytest.mark.parametrize("status, code", [(429, "insufficient_quota"), (400, None), (401, None), (404, "model_not_found")])
def test_an_error_that_waiting_does_not_cure_is_not_tried_again(ctx, task, status, code):
    with serving(first=[busy(status, code)] * 9) as (url, seen), pytest.raises(BackendError):
        ask(ctx, task, openai(url))
    assert len(seen) == 1


def _after(seconds):
    from email.utils import formatdate
    from time import time

    return formatdate(time() + seconds, usegmt=True)


@pytest.mark.parametrize("header, low, high", [("7", 7, 7), (40, 20, 40), ("99999", 60, 60), ("soon", 2, 2), ("nan", 2, 2),
                                               ("-5", 2, 2), (-40, 2, 2)],
                         ids=["seconds", "date", "too_long", "words", "nan", "negative", "past"])
def test_the_wait_the_server_asks_for_is_kept_up_to_a_minute(monkeypatch, header, low, high):
    monkeypatch.undo()
    header = _after(header) if isinstance(header, int) else header
    with serving(first=[busy(429, **{"retry-after": header})]) as (url, _), pytest.raises(Retryable) as e:
        openai(url).complete("p", "q")
    assert low <= retries.wait_s(1, e.value.after) <= high
