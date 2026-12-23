from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent.models.base import BackendError  # noqa: E402

import test_openai_compat as chat  # noqa: E402
import test_openai_responses as resp  # noqa: E402


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")


class Broken(chat.FakeClient):
    def stream(self, method, url, **kw):
        raise ConnectionError("refused")


def test_chat_pieces_reach_on_chunk_in_order_and_skip_noise():
    lines = ["", ": keep-alive", "event: delta", "data: not json",
             *chat.sse('{"choices":[{"delta":{"content":"Jup"}}]}',
                       '{"choices":[{"delta":{"content":""}}]}',
                       '{"choices":[{"delta":{"content":"iter"}}]}',
                       '{"choices":[{"delta":{},"finish_reason":"stop"}]}')]
    b, _ = chat.backend(lines)
    got = []
    r = b.complete("s", "u", None, 64, 0.0, on_chunk=got.append)
    assert got == ["Jup", "iter"] and r.text == "Jupiter"
    assert r.raw == {"finish_reason": "stop", "usage_reported": False}
    assert r.usage.output_tokens == 2


def test_chat_stops_reading_at_done():
    lines = chat.sse('{"choices":[{"delta":{"content":"a"}}]}') + [
        'data: {"choices":[{"delta":{"content":"after"}}]}']
    b, _ = chat.backend(lines)
    assert b.complete("s", "u", None, 64, 0.0).text == "a"


def test_chat_finish_without_done_is_a_reply():
    lines = ['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}']
    b, _ = chat.backend(lines)
    assert b.complete("s", "u", None, 64, 0.0).text == "ok"


def test_chat_text_without_done_or_finish_is_an_error():
    b, _ = chat.backend(['data: {"choices":[{"delta":{"content":"cut"}}]}'])
    with pytest.raises(BackendError, match="ended with no finish_reason"):
        b.complete("s", "u", None, 64, 0.0)


def test_chat_empty_stream_is_an_error():
    b, _ = chat.backend(['data: {"choices":[{"delta":{}}]}'])
    with pytest.raises(BackendError, match="ended with no content and no finish_reason"):
        b.complete("s", "u", None, 64, 0.0)


def test_chat_empty_stream_with_done_is_an_empty_reply():
    b, _ = chat.backend(chat.sse('{"choices":[{"delta":{}}]}'))
    assert b.complete("s", "u", None, 64, 0.0).text == ""


def test_chat_first_of_several_tool_calls_is_the_action():
    lines = chat.sse(
        '{"choices":[{"delta":{"tool_calls":[{"index":1,"function":{"name":"b","arguments":"{}"}}]}}]}',
        '{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"a","arguments":"[1]"}}]}}]}',
        '{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}')
    b, _ = chat.backend(lines)
    assert json.loads(b.complete("s", "u", None, 64, 0.0).text) == {"kind": "action", "tool": "a", "args": {}}


def test_chat_transport_failure_names_the_endpoint():
    b = chat.OpenAICompatibleBackend("t", chat.cfg(), client=Broken([]))
    with pytest.raises(BackendError, match=r"^openai-compatible call failed at http://127.0.0.1:9/v1: refused$"):
        b.complete("s", "u", None, 64, 0.0)


def test_responses_stops_reading_at_completed():
    lines = resp.TEXT + resp.ev({"type": "response.output_text.delta", "delta": "after"})
    b, _ = resp.backend(lines)
    got = []
    assert b.complete("P", "T", on_chunk=got.append).text == "Jupiter" and got == ["Jup", "iter"]


def test_responses_ignores_done_and_noise():
    lines = ["", ": ping", "data: [DONE]", "data: nope", *resp.TEXT]
    b, _ = resp.backend(lines)
    assert b.complete("P", "T").text == "Jupiter"


def test_responses_text_falls_back_to_the_final_output():
    final = resp.completed()
    final["response"]["output"] = [
        {"type": "reasoning", "content": [{"type": "output_text", "text": "no"}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Hel"},
                                        {"type": "refusal", "text": "x"},
                                        {"type": "output_text", "text": "lo"}]}]
    b, _ = resp.backend(resp.ev(final))
    r = b.complete("P", "T")
    assert r.text == "Hello" and r.raw["content"] == [{"type": "text", "text": "Hello"}]
    assert r.raw["model"] == "gpt-6.2-sol" and r.raw["usage_reported"] is True


def test_responses_arguments_streamed_without_a_done_item():
    lines = resp.CALL[:9] + resp.ev(resp.completed())
    b, _ = resp.backend(lines)
    r = b.complete("P", "T", tools=resp.TOOLS)
    assert r.raw["content"] == [{"type": "tool_use", "id": "call_9", "name": "read_file",
                                 "input": {"path": "a.py"}}]


def test_responses_transport_failure_names_the_endpoint():
    b = resp.OpenAICompatibleBackend("t", resp.cfg(), client=Broken([]))
    with pytest.raises(BackendError,
                       match=r"^responses call failed at https://api.openai.com/v1: ConnectionError: refused$"):
        b.complete("P", "T")
