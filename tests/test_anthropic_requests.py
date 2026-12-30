from __future__ import annotations

import json
import sys
from types import SimpleNamespace as NS

import pytest

from agent.config import BackendConfig
from agent.execute.loop.turn import MIN_ANSWER
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError, PlanLimit
from agent.models.claude_cli import ClaudeCliBackend
from test_anthropic_streaming import FakeMessages, FakeStream, final
from test_claude_cli import FAKE, OK, assistant, delta, result

TOOLS = [{"name": "read_file", "input_schema": {"type": "object"}}]
ONE = {"type": "auto", "disable_parallel_tool_use": True}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(d))

    def make(*scripts, **kw):
        for i, lines in enumerate(scripts, 1):
            name = "script.jsonl" if len(scripts) == 1 else f"script-{i}.jsonl"
            (d / name).write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        cfg = BackendConfig(kind="claude_cli", model=kw.pop("model", "sonnet"),
                            command=[sys.executable, str(FAKE)], **kw)
        return ClaudeCliBackend("plan", cfg)
    make.dir = d
    make.call = lambda n=1: json.loads((d / f"call-{n}.json").read_text(encoding="utf-8"))
    return make


def asked(**cfg):
    client = NS(messages=FakeMessages(FakeStream(["ok"], final("ok"))))
    b = AnthropicBackend("review", BackendConfig(kind="anthropic", model="claude-opus-5", **cfg), client=client)
    return b, client


def extra_body(fake, n=1):
    return json.loads(json.loads(fake.call(n)["files"]["settings.json"])["env"]["CLAUDE_CODE_EXTRA_BODY"])


def test_tools_ask_for_one_tool_use_and_omit_tool_choice_otherwise():
    b, client = asked()
    b.complete("P", "t", tools=TOOLS)
    assert client.messages.kwargs["tool_choice"] == ONE
    b2, client2 = asked()
    b2.complete("P", "t")
    assert "tool_choice" not in client2.messages.kwargs


def test_thinking_leaves_room_for_an_answer_and_a_plain_request_does_not_grow():
    b, client = asked(max_output_tokens=2048)
    b.complete("P", "t", max_tokens=512)
    assert client.messages.kwargs["max_tokens"] >= MIN_ANSWER
    assert client.messages.kwargs["thinking"] == {"type": "adaptive"}
    b2, client2 = asked(max_output_tokens=2048, thinking="disabled")
    b2.complete("P", "t", max_tokens=512)
    assert client2.messages.kwargs["max_tokens"] == 2048
    assert client2.messages.kwargs["thinking"] == {"type": "disabled"}


def test_thinking_does_not_ask_past_the_window_and_never_asks_for_less_than_before():
    b, client = asked(max_output_tokens=2048, context_window=3000)
    b.complete("P", "t", max_tokens=512)
    assert 2048 < client.messages.kwargs["max_tokens"] <= 3000
    b, client = asked(max_output_tokens=8000, context_window=3000)
    b.complete("P", "t", max_tokens=512)
    assert client.messages.kwargs["max_tokens"] == 8000


def test_the_cli_gives_thinking_room_on_a_short_review(fake):
    fake(OK, max_output_tokens=2048).complete("P", "t", max_tokens=512)
    assert extra_body(fake, 1)["max_tokens"] >= MIN_ANSWER
    fake(OK, max_output_tokens=2048, thinking="disabled").complete("P", "t", max_tokens=512)
    assert extra_body(fake, 2)["max_tokens"] == 2048
    fake(OK, max_output_tokens=2048, context_window=3000).complete("P", "t", max_tokens=512)
    n = extra_body(fake, 3)["max_tokens"]
    assert 2048 < n <= 3000


@pytest.mark.parametrize("word", ["session", "weekly", "Opus", "Sonnet"])
def test_a_spent_plan_in_the_result_text_is_a_plan_limit(fake, word):
    text = f"You've hit your {word} limit · resets 3:45pm"
    with pytest.raises(PlanLimit, match="resets 3:45pm") as e:
        fake([result(is_error=True, result=text)]).complete("P", "t")
    assert text in str(e.value) and isinstance(e.value, BackendError)


def test_plan_limit_words_count_only_at_the_start_of_an_error(fake):
    text = "You've hit your session limit · resets 3:45pm"
    with pytest.raises(PlanLimit, match="resets 3:45pm"):
        fake([result(is_error=True, result=text)]).complete("P", "t")
    later = "try again. " + text
    with pytest.raises(BackendError) as e:
        fake([result(is_error=True, result=later)]).complete("P", "t")
    assert not isinstance(e.value, PlanLimit)
    r = fake([delta("hel"), delta("lo"), assistant({"type": "text", "text": "hello"}),
              result(result=text)]).complete("P", "t")
    assert r.text == "hello"
