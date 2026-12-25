from __future__ import annotations

import inspect
import io
import json
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from rich.console import Console

from agent import keystore, tokens
from agent.config import BackendConfig
from agent.cost import BudgetStop, Price, price, run_ledger
from agent.execute.loop import run_task
from agent.kernel.types import TokenUsage
from agent.models import stall, tiers
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError, Billing, Retryable
from agent.models.ollama import OllamaBackend
from agent.models.openai_compat import OpenAICompatibleBackend
from agent.models.registry import build_backend
from fake_model_server import claude_reply, said, serving, sse
from test_anthropic_streaming import FakeMessages, FakeStream
from test_openai_compat import FakeClient
from test_openai_responses import completed, ev

ROOT = Path(__file__).resolve().parents[1]
STOP = said(finish="stop")
USED = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 1_000_000}}
TOOLS = [{"name": "read_file", "description": "read", "input_schema": {"type": "object"}}]
KEY = "sk-live-0123456789abcdef"


@pytest.fixture(autouse=True)
def _fresh():
    tiers.forget()
    stall.reset_rates()
    stall.reset_injection_counter()
    yield
    tiers.forget()
    stall.reset_rates()


def openai(lines=(), **cfg):
    base = {"kind": "openai", "model": "gpt-6.2-sol", "base_url": "http://127.0.0.1:9/v1", **cfg}
    client = FakeClient(list(lines))
    return OpenAICompatibleBackend("cloud", BackendConfig(**base), client=client), client


def ollama(url, **cfg):
    return OllamaBackend("cloud", BackendConfig(kind="ollama", model="m", endpoint=url, **cfg))


# ---- M9: a Claude model is never sent a temperature

def test_a_minimal_claude_setup_makes_its_first_call(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    with serving(*claude_reply("hello")) as (url, seen):
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"))
        b._client = b.client.with_options(base_url=url)
        assert b.complete("p", "t").text == "hello"
    assert "temperature" not in seen[0]["json"]


@pytest.mark.parametrize("accepts", [True, False])
def test_the_claude_program_is_not_told_a_temperature(tmp_path, accepts):
    b = build_backend("plan", BackendConfig(kind="claude_cli", model="opus", accepts_temperature=accepts))
    b._files(tmp_path, "p", None, 100, None)
    env = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["env"]
    assert "temperature" not in json.loads(env["CLAUDE_CODE_EXTRA_BODY"])


def test_the_installed_library_takes_every_field_the_adapter_sends():
    from anthropic.resources.messages import Messages

    msg = NS(content=[NS(type="text", text="ok")], stop_reason="end_turn", stop_details=None, model="claude-opus-5",
             usage=NS(input_tokens=1, output_tokens=1))
    client = NS(messages=FakeMessages(FakeStream(["ok"], msg)))
    AnthropicBackend("c", BackendConfig(kind="anthropic", model="claude-opus-5"), client=client).complete(
        "p", "t", tools=TOOLS, schema={"type": "object"})
    assert set(client.messages.kwargs) <= set(inspect.signature(Messages.stream).parameters)


def test_the_oldest_anthropic_library_allowed_is_one_the_adapter_was_run_on():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    low = next(re.fullmatch(r"anthropic>=([\d.]+)", d) for d in deps if d.startswith("anthropic")).group(1)
    assert tuple(map(int, low.split("."))) >= (0, 122), f"{low} has no output_config, no thinking and no Models API"


# ---- B8: normal and live speed in one unit

class Clock:
    now = 1000.0

    def time(self):
        return self.now


def test_an_answer_at_normal_speed_after_heavy_thinking_is_not_a_stall(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(stall, "time", clock)

    def pieces(n, per_s):
        for _ in range(n):
            clock.now += 1 / per_s
            yield "word "

    def call(n, per_s, out_tokens):
        msg = NS(content=[NS(type="text", text="ok")], stop_reason="end_turn", stop_details=None, model="claude-opus-5",
                 usage=NS(input_tokens=1, output_tokens=out_tokens))
        client = NS(messages=FakeMessages(FakeStream(pieces(n, per_s), msg)))
        return AnthropicBackend("c", BackendConfig(kind="anthropic", model="claude-opus-5"),
                                client=client).complete("p", "t")

    for _ in range(3):
        call(60, 30, out_tokens=20_000)
    assert call(30 * 90, 30, out_tokens=4_000).text == "ok"
    with pytest.raises(stall.ModelStall):
        call(200, 2, out_tokens=400)


def test_a_reply_too_short_to_time_sets_no_normal_speed(monkeypatch):
    monkeypatch.setattr(stall, "time", Clock())
    for _ in range(5):
        w = stall.StallWatch("k")
        w.count("whole reply")
        w.finish()
    assert stall.median_rate("k") is None


# ---- B9: an error in mid-answer is a failed call

BOOM = {"error": {"message": "engine died", "code": "server_error"}}


@pytest.mark.parametrize("lines, cut", [(sse(said("half"), BOOM), False), (sse(said("half"), done=False), False),
                                        (sse(said("half"), done=False), True)], ids=["error", "no_finish", "dropped"])
def test_a_half_openai_answer_is_a_failed_call_and_is_not_retried(lines, cut):
    with serving(*lines, cut=cut) as (url, _):
        b = OpenAICompatibleBackend("c", BackendConfig(kind="openai", model="m", base_url=url))
        with pytest.raises(BackendError) as e:
            b.complete("p", "t")
    assert not isinstance(e.value, Retryable)


@pytest.mark.parametrize("lines, cut", [(sse(BOOM), False), (sse(said(), done=False), False), (["", ""], True)],
                         ids=["error", "no_finish", "dropped"])
def test_an_openai_failure_before_any_text_may_be_tried_again(lines, cut):
    with serving(*lines, cut=cut) as (url, _):
        with pytest.raises(Retryable):
            OpenAICompatibleBackend("c", BackendConfig(kind="openai", model="m", base_url=url)).complete("p", "t")


def test_an_error_the_server_will_repeat_is_not_tried_again():
    for code, kind in (("context_length_exceeded", BackendError), ("insufficient_quota", Billing)):
        b, _ = openai(sse({"error": {"message": "no", "code": code}}))
        with pytest.raises(kind) as e:
            b.complete("p", "t")
        assert not isinstance(e.value, Retryable)


def test_a_responses_failure_before_any_text_may_be_tried_again():
    failed = {"type": "response.failed", "response": {"error": {"code": "server_error", "message": "boom"}}}
    b, _ = openai(ev(failed), api_mode="responses")
    with pytest.raises(Retryable):
        b.complete("p", "t")
    b, _ = openai(ev({"type": "response.output_text.delta", "delta": "half"}, failed), api_mode="responses")
    with pytest.raises(BackendError) as e:
        b.complete("p", "t")
    assert not isinstance(e.value, Retryable)


HALF = json.dumps({"message": {"content": "half"}})
ERR = json.dumps({"error": "model runner has unexpectedly stopped"})


@pytest.mark.parametrize("lines, again", [([HALF, ERR], False), ([HALF], False), ([ERR], True), ([], True)],
                         ids=["error", "no_done", "error_first", "nothing"])
def test_a_broken_ollama_answer_is_a_failed_call(lines, again):
    with serving(*lines) as (url, _):
        with pytest.raises(BackendError) as e:
            ollama(url).complete("p", "t")
    assert isinstance(e.value, Retryable) is again
    assert "unexpectedly stopped" in str(e.value) or ERR not in lines


CLAUDE_BUSY = ["event: error",
               'data: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}', ""]


@pytest.mark.parametrize("keep, end, again", [(9, [], False), (3, [], True), (9, CLAUDE_BUSY, False),
                                             (3, CLAUDE_BUSY, True)],
                         ids=["half", "nothing", "half_then_error", "error_first"])
def test_a_claude_answer_that_never_finishes_is_a_failed_call(monkeypatch, keep, end, again):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    with serving(*claude_reply("half")[:keep], *end) as (url, _):
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"))
        b._client = b.client.with_options(base_url=url)
        with pytest.raises(BackendError) as e:
            b.complete("p", "t")
    assert isinstance(e.value, Retryable) is again


NATIVE = {"trust_tier": "local", "tool_call_mode": "native", "thinking": "disabled"}


@pytest.mark.parametrize("text, finish", [("", "stop"), ("  \n", "stop"), ("The answer is", "length"), ("", "length")])
def test_native_tool_mode_refuses_an_empty_or_cut_reply(text, finish):
    b, _ = openai(sse(said(text), said(finish=finish)), **NATIVE)
    with pytest.raises(BackendError):
        b.complete("p", "t", tools=TOOLS)
    end = json.dumps({"done": True, "done_reason": finish})
    with serving(json.dumps({"message": {"content": text}}), end) as (url, _):
        with pytest.raises(BackendError):
            ollama(url, **NATIVE).complete("p", "t", tools=TOOLS)
    reason = {"length": ("incomplete", {"reason": "max_output_tokens"})}.get(finish, ("completed", None))
    end = {"type": f"response.{reason[0]}", "response": {"incomplete_details": reason[1]}}
    b, _ = openai(ev({"type": "response.output_text.delta", "delta": text}, end), api_mode="responses", **NATIVE)
    with pytest.raises(BackendError):
        b.complete("p", "t", tools=TOOLS)


def test_native_tool_mode_still_takes_an_answer_and_a_call():
    b, _ = openai(sse(said('{"x": 1}'), STOP), **NATIVE)
    assert b.complete("p", "t", tools=TOOLS).text == '{"x": 1}'
    call = said(tool_calls=[{"index": 0, "function": {"name": "read_file", "arguments": "{}"}}], finish="tool_calls")
    b, _ = openai(sse(call), **NATIVE)
    assert json.loads(b.complete("p", "t", tools=TOOLS).text)["tool"] == "read_file"


def test_an_empty_native_reply_does_not_finish_the_task(ctx, task, monkeypatch):
    monkeypatch.setattr("agent.retries.wait_s", lambda n, after: 0.0)
    ctx.backends["cloud"], client = openai(sse(said(""), STOP), **NATIVE)
    r = run_task(ctx, task.id)
    assert r.status == "crashed" and r.answer is None
    assert len(client.sent) == 1 + ctx.config.limits.max_retries


# ---- B10, Z28: what the cache is worth

def test_cached_openai_tokens_are_billed_once():
    rates = {"input_cost_per_mtok": 5.0, "cache_read_per_mtok": 0.5}
    b, _ = openai(sse(STOP, {"choices": [], "usage": USED}), **rates)
    u = b.complete("p", "t").usage
    assert (u.input_tokens, u.cache_read_tokens) == (0, 1_000_000) and b.price.of(u) == pytest.approx(0.5)
    b, _ = openai(ev(completed({"input_tokens": 120, "input_tokens_details": {"cached_tokens": 100}})),
                  api_mode="responses", **rates)
    u = b.complete("p", "t").usage
    assert (u.input_tokens, u.cache_read_tokens) == (20, 100)


def test_the_cache_hit_figure_counts_tokens_written_to_the_cache(ctx, task):
    from agent.control.analytics import usage
    from conftest import record_call

    record_call(ctx.conn, task.id, "cloud", "step", TokenUsage(input_tokens=100, cache_write_tokens=900), 0.0, 1)
    record_call(ctx.conn, task.id, "cloud", "step", TokenUsage(input_tokens=100, cache_read_tokens=900), 0.0, 1)
    assert run_ledger(ctx.conn, task.id)["cache_hit_rate"] == pytest.approx(0.45)
    assert ctx.telemetry.metrics(task.id).cache_hit_ratio == pytest.approx(0.45)
    assert usage(ctx.conn, 7)["totals"]["cache_hit_rate"] == pytest.approx(0.45)


# ---- M1: a paid model with no known price

GROK = {"model": "grok-4.6", "base_url": "https://api.grok.com/v1"}


def test_an_unknown_paid_model_is_charged_the_highest_known_price():
    p = price(BackendConfig(kind="openai", **GROK))
    assert (p.input, p.output, p.cache_read, p.cache_write, p.estimated) == (10.0, 50.0, 1.0, 12.5, True)


@pytest.mark.parametrize("cfg", [
    {"kind": "openai", **GROK, "trust_tier": "local"}, {"kind": "ollama", "model": "qwen3:8b"},
    {"kind": "mock", "model": "x"}, {"kind": "copilot", "model": "gpt-6"}, {"kind": "grok_cli"},
    {"kind": "openai", "model": "gpt-6", "auth": "siwc", "api_mode": "responses"},
    {"kind": "openai", **GROK, "input_cost_per_mtok": 0.0},
    {"kind": "anthropic", "model": "claude-opus-5", "output_cost_per_mtok": 0}])
def test_a_plan_a_local_model_and_a_stated_price_are_not_estimated(cfg):
    assert price(BackendConfig(**cfg)) == Price()


def test_an_unknown_paid_model_stops_at_its_budget_and_the_user_is_told(ctx, task, monkeypatch):
    from agent import stream

    used = {"choices": [], "usage": {"prompt_tokens": 1_000, "completion_tokens": 1_000}}
    ctx.backends["cloud"], _ = openai(sse(said("ok"), STOP, used), **GROK)
    ctx.config.cost.run_budget_usd = 0.1
    told = []
    off = stream.subscribe(task.id, lambda kind, d: told.append(d["text"]) if kind == "notice" else None)
    try:
        for _ in range(2):
            ctx.call_model(task, "cloud", "step", prefix="p", tail="t")
        with pytest.raises(BudgetStop):
            ctx.call_model(task, "cloud", "step", prefix="p", tail="t")
    finally:
        off()
    assert [t for t in told if "grok-4.6" in t and "estimate" in t and "input_cost_per_mtok" in t] == told[:1]
    from agent import retries, schedule

    assert [(n["kind"], n["text"]) for n in retries.recent(ctx, 0)] == [("price", told[0])]
    out = io.StringIO()
    schedule.cmd_notifications(ctx, NS(all=True, seen=False), Console(file=out, width=500))
    assert told[0] in out.getvalue()
    flags = ctx.conn.execute("SELECT DISTINCT price_flag FROM calls WHERE outcome='returned'").fetchall()
    assert flags == [("tier_max",)]


# ---- M4: a key with a stray line break, and a key inside an error

@pytest.mark.parametrize("saved", [KEY + "\n", f"  {KEY}\r\n"])
def test_a_key_is_trimmed_when_saved_and_when_read(monkeypatch, saved):
    keystore.put("OPENAI_API_KEY", saved)
    b, client = openai(sse(said("ok"), STOP), api_key_env="OPENAI_API_KEY")
    b.complete("p", "t")
    monkeypatch.setenv("OPENAI_API_KEY", saved)
    b.complete("p", "t")
    assert [h["Authorization"] for h in client.headers] == [f"Bearer {KEY}"] * 2


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_the_anthropic_key_is_trimmed_too(monkeypatch, name):
    monkeypatch.setenv(name, KEY + "\n")
    with serving(*claude_reply()) as (url, seen):
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"))
        b._client = b.client.with_options(base_url=url)
        b.complete("p", "t")
    sent = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert KEY in (sent.get("x-api-key"), sent.get("authorization", "").removeprefix("Bearer "))


@pytest.mark.parametrize("key", [KEY, "sk-live-0123\n456789abcdef"])
def test_an_error_that_quotes_the_key_is_stored_without_it(ctx, task, monkeypatch, key):
    class Quoting(FakeClient):
        def stream(self, method, url, headers=None, **kw):
            raise ValueError(f"Illegal header value {headers['Authorization'].encode()!r}")

    monkeypatch.setenv("OPENAI_API_KEY", key)
    cfg = BackendConfig(kind="openai", api_key_env="OPENAI_API_KEY", **GROK)
    ctx.config.backends["cloud"] = cfg
    ctx.backends["cloud"] = OpenAICompatibleBackend("cloud", cfg, client=Quoting([]))
    run_task(ctx, task.id)
    error = ctx.log.last(task.id, "task.crashed")["payload"]["error"]
    assert "Illegal header value" in error and "0123" not in error and "456789" not in error


def test_a_claude_error_that_quotes_the_key_is_told_without_it(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    with serving(json.dumps({"error": {"message": f"unknown key {KEY}"}}), status=401) as (url, _):
        b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"))
        b._client = b.client.with_options(base_url=url)
        with pytest.raises(BackendError, match="unknown key") as e:
            b.complete("p", "t")
    assert KEY not in str(e.value)


# ---- M8: a refusal is a refusal

NO = "I can't help with that."


@pytest.mark.parametrize("lines, mode", [
    (sse(said(refusal="I can't "), said(refusal="help with that."), STOP), "chat_completions"),
    (sse(said("part"), said(finish="content_filter")), "chat_completions"),
    (ev({"type": "response.refusal.delta", "delta": "I can't "},
        {"type": "response.refusal.delta", "delta": "help with that."}, completed()), "responses"),
    (ev({"type": "response.completed", "response": {"output": [{"type": "message", "content": [
        {"type": "refusal", "refusal": NO}]}]}}), "responses"),
    (ev({"type": "response.incomplete", "response": {"incomplete_details": {"reason": "content_filter"}}}), "responses"),
], ids=["chat", "chat_filter", "responses", "responses_final", "responses_filter"])
def test_an_openai_refusal_is_reported_and_not_retried(lines, mode):
    b, _ = openai(lines, api_mode=mode)
    with pytest.raises(BackendError, match="declined the request") as e:
        b.complete("p", "t")
    assert not isinstance(e.value, Retryable)
    assert NO in str(e.value) or "content_filter" in str(e.value)


# ---- M10: room to think

@pytest.mark.parametrize("mode, field", [("chat_completions", "max_completion_tokens"),
                                         ("responses", "max_output_tokens")])
def test_a_review_by_a_thinking_model_has_room_to_think(mode, field):
    lines = sse(said("ok"), STOP) if mode == "chat_completions" else ev(completed())
    for thinking, want in (("adaptive", 16_000), ("disabled", 512)):
        b, client = openai(lines, api_mode=mode, max_tokens_field="max_completion_tokens", max_output_tokens=16_000,
                           thinking=thinking)
        b.complete("p", "t", max_tokens=512)
        assert client.sent[0]["json"][field] == want


def test_a_review_by_a_thinking_ollama_model_has_room_to_think():
    with serving(json.dumps({"message": {"content": "ok"}, "done": True})) as (url, seen):
        for thinking in ("adaptive", "disabled"):
            ollama(url, thinking=thinking, max_output_tokens=4096).complete("p", "t", max_tokens=512)
    assert [s["json"]["options"]["num_predict"] for s in seen] == [4096, 512]


# ---- M11: estimates for a tier name

def _calls(ctx, model, slope, n=40):
    ctx.conn.executemany(
        "INSERT INTO calls(task_id, backend, model, purpose, input_tokens, cache_read_tokens, est_input_tokens, "
        "created_at, outcome) VALUES ('t','cloud',?,'step',?,0,?,0,'returned')",
        [(model, int(slope * e), e) for e in range(900, 900 + 30 * n, 30)])


@pytest.mark.parametrize("served", ["claude-opus-5-5", "claude-opus-5-5-20261001", "opus[1m]"])
def test_estimates_adjust_for_a_tier_name(ctx, served):
    _calls(ctx, "claude-opus-4-6", 1.5)
    _calls(ctx, "claude-sonnet-5-5", 2.5)
    _calls(ctx, served, 2.0)
    _calls(ctx, "claude-sonnet-5-5", 2.5)
    cal = tokens.calibration(ctx.conn, "cloud", "opus")
    assert cal.fitted and cal.slope == pytest.approx(2.0, abs=0.01)


def test_our_own_estimates_say_nothing_about_the_estimates(ctx):
    _calls(ctx, "claude-opus-5-5", 2.0)
    _calls(ctx, "claude-opus-5-5", 1.0)
    ctx.conn.execute("UPDATE calls SET price_flag='tokens_estimated' WHERE input_tokens=est_input_tokens")
    assert tokens.calibration(ctx.conn, "cloud", "claude-opus-5-5").slope == pytest.approx(2.0, abs=0.01)


def test_estimates_for_a_tier_follow_the_model_it_resolves_to(ctx):
    _calls(ctx, "claude-opus-5-5", 2.0)
    tiers.resolve(_listing("claude-opus-5-5", "claude-opus-6"), "opus")
    assert not tokens.calibration(ctx.conn, "cloud", "opus").fitted, "another model's calls say nothing about this one"


# ---- M16: the user's own Ollama

class _NoCalls:
    def __getattr__(self, name):
        pytest.fail(f"the client was used: {name}")


@pytest.mark.parametrize("mode", ["chat_completions", "responses"])
def test_an_openai_style_address_never_reaches_the_users_ollama(mode):
    cfg = BackendConfig(kind="openai", model="m", base_url="http://localhost:11434/v1", api_mode=mode)
    b = OpenAICompatibleBackend("c", cfg, client=_NoCalls())
    with pytest.raises(BackendError, match="user's own"):
        b.complete("p", "t")
    assert b.available() is False


def test_an_anthropic_style_address_never_reaches_the_users_ollama(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:11434")
    with pytest.raises(BackendError, match="user's own"):
        AnthropicBackend("c", BackendConfig(kind="anthropic", model="claude-opus-5")).client  # noqa: B018


# ---- Z29: the price of a tier name

def _listing(*ids):
    return NS(models=NS(list=lambda: [NS(id=m, created_at=i, capabilities=None) for i, m in enumerate(ids)]))


def test_a_tier_name_is_priced_as_the_newest_model_in_the_live_list():
    assert price(BackendConfig(kind="claude_cli", model="opus")).input == 4.0, "offline: the newest listed price"
    tiers.resolve(_listing("claude-opus-5-5", "claude-opus-5"), "opus")
    p = price(BackendConfig(kind="claude_cli", model="opus"))
    assert (p.input, p.estimated) == (5.0, False)
    tiers.forget()
    tiers.resolve(_listing("claude-opus-5-5", "claude-opus-7"), "opus")
    assert price(BackendConfig(kind="claude_cli", model="opus")).estimated


def test_a_resolved_tier_updates_the_backends_own_price():
    msg = NS(content=[NS(type="text", text="ok")], stop_reason="end_turn", stop_details=None, model="claude-opus-5",
             usage=NS(input_tokens=1, output_tokens=1))
    client = _listing("claude-opus-5-5", "claude-opus-5")
    client.messages = FakeMessages(FakeStream(["ok"], msg))
    b = AnthropicBackend("c", BackendConfig(kind="anthropic", model="opus"), client=client)
    b.complete("p", "t")
    assert b.price.input == 5.0
    own = AnthropicBackend("c", BackendConfig(kind="anthropic", model="opus", input_cost_per_mtok=9.0), client=client)
    own.complete("p", "t")
    assert own.price.input == 9.0


def test_the_newest_models_have_their_list_price():
    for model, want in (("claude-opus-5-6", (4.0, 20.0, 0.20)), ("claude-sonnet-5-6", (2.0, 10.0, 0.10))):
        p = price(BackendConfig(kind="anthropic", model=model))
        assert ((p.input, p.output, p.cache_read), p.estimated) == (want, False)


def test_a_server_cannot_dress_up_or_repeat_the_price_notice(ctx, task):
    from agent import retries
    from agent.cost import _tell_estimated

    for i in range(3):
        ctx.conn.execute("INSERT INTO calls(task_id, backend, purpose, model, price_flag, outcome, created_at) "
                         "VALUES (?, 'cloud', 'step', ?, 'tier_max', 'returned', 1.0)", (task.id, f"m{i}\x1b[2K\u202e" + "x" * 900))
        _tell_estimated(ctx, task.id)
    [n] = retries.recent(ctx, 0)
    assert "input_cost_per_mtok" in n["text"] and n["text"].isprintable() and len(n["text"]) < 400
