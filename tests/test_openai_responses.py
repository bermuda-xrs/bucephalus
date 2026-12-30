from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent import keystore, siwc  # noqa: E402
from agent.config import BackendConfig  # noqa: E402
from agent.models.base import Billing, BackendError, NotLoggedIn, PlanLimit  # noqa: E402
from agent.models.chatgpt import ChatGPTBackend  # noqa: E402
from agent.models.openai_compat import OpenAICompatibleBackend  # noqa: E402

from test_openai_compat import FakeClient  # noqa: E402

TOKEN = "eyJ.siwc-" + "t" * 900
TOOLS = [{"name": "read_file", "description": "read", "input_schema": {
    "type": "object", "properties": {"path": {"type": "string"}}}}]


def ev(*events: dict) -> list[str]:
    out = []
    for e in events:
        out += [f"event: {e['type']}", f"data: {json.dumps(e)}", ""]
    return out


def completed(usage=None, status="completed"):
    return {"type": f"response.{status}", "response": {"id": "resp_1", "status": status, "usage": usage or {
        "input_tokens": 120, "input_tokens_details": {"cached_tokens": 100}, "output_tokens": 7,
        "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 127}}}


TEXT = ev({"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}},
          {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": "Jup"},
          {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": "iter"},
          {"type": "response.output_text.done", "item_id": "msg_1", "text": "Jupiter"},
          completed())

CALL = ev({"type": "response.output_item.added", "output_index": 0, "item": {
              "type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "read_file", "arguments": ""}},
          {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0,
           "delta": '{"path":'},
          {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0,
           "delta": '"a.py"}'},
          {"type": "response.output_item.done", "output_index": 0, "item": {
              "type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "read_file",
              "arguments": '{"path":"a.py"}'}},
          completed())


def cfg(**kw):
    base = dict(kind="openai", model="gpt-6.2-sol", base_url="https://api.openai.com/v1",
                api_key_env="OPENAI_API_KEY", api_mode="responses")
    base.update(kw)
    return BackendConfig(**base)


def backend(lines, status=200, body="", **kw):
    c = FakeClient(lines, status, body)
    return OpenAICompatibleBackend("t", cfg(**kw), client=c), c


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")


def test_text_streams_to_on_chunk_with_usage():
    b, c = backend(TEXT)
    got = []
    r = b.complete("SYSTEM", "TAIL", on_chunk=got.append, max_tokens=100)
    assert r.text == "Jupiter" and got == ["Jup", "iter"]
    assert r.usage.input_tokens == 20 and r.usage.output_tokens == 7 and r.usage.cache_read_tokens == 100
    sent = c.sent[0]
    assert sent["url"] == "https://api.openai.com/v1/responses"
    body = sent["json"]
    assert body["instructions"] == "SYSTEM"
    assert body["input"] == [{"role": "user", "content": "TAIL"}]
    assert body["stream"] is True and body["store"] is False and body["max_output_tokens"] == b.cfg.max_output_tokens
    assert "messages" not in body
    assert c.headers[0]["Authorization"] == "Bearer sk-test"
    assert r.raw["stop_reason"] == "end_turn"
    assert r.raw["content"] == [{"type": "text", "text": "Jupiter"}]


def test_function_call_maps_to_anthropic_shaped_raw():
    b, c = backend(CALL)
    r = b.complete("P", "T", tools=TOOLS)
    assert json.loads(r.text) == {"kind": "action", "tool": "read_file", "args": {"path": "a.py"}}
    assert r.raw["stop_reason"] == "tool_use"
    assert r.raw["content"] == [{"type": "tool_use", "id": "call_9", "name": "read_file",
                                 "input": {"path": "a.py"}}]
    assert c.sent[0]["json"]["tools"] == [{"type": "function", "name": "read_file", "description": "read",
                                          "parameters": TOOLS[0]["input_schema"], "strict": False}]


def test_schema_goes_to_text_format():
    b, c = backend(TEXT)
    b.complete("P", "T", schema={"type": "object"})
    assert c.sent[0]["json"]["text"] == {"format": {"type": "json_schema", "name": "response",
                                                    "schema": {"type": "object"}, "strict": False}}


def test_stream_without_completed_is_an_error():
    b, _ = backend(TEXT[:-3])
    with pytest.raises(BackendError, match="response.completed"):
        b.complete("P", "T")


def test_incomplete_is_reported_as_max_tokens():
    b, _ = backend(TEXT[:-3] + ev({"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"input_tokens": 5, "output_tokens": 9}}}))
    r = b.complete("P", "T")
    assert r.text == "Jupiter" and r.raw["stop_reason"] == "max_tokens" and r.usage.output_tokens == 9


def test_failed_event_is_backend_error():
    b, _ = backend(ev({"type": "response.failed", "response": {"status": "failed", "error": {
        "code": "server_error", "message": "boom"}}}))
    with pytest.raises(BackendError, match="boom"):
        b.complete("P", "T")


def test_error_event_is_backend_error():
    b, _ = backend(ev({"type": "error", "code": "invalid_prompt", "message": "bad input", "param": None}))
    with pytest.raises(BackendError, match="bad input"):
        b.complete("P", "T")


def test_http_error_body_surfaces():
    body = json.dumps({"error": {"message": "no such model", "type": "invalid_request_error",
                                 "code": "model_not_found"}})
    b, _ = backend([], status=404, body=body)
    with pytest.raises(BackendError, match="model_not_found"):
        b.complete("P", "T")


def test_insufficient_quota_is_billing():
    body = json.dumps({"error": {"message": "quota", "type": "insufficient_quota", "code": "insufficient_quota"}})
    b, _ = backend([], status=429, body=body)
    with pytest.raises(Billing):
        b.complete("P", "T")


def test_chat_completions_mode_unchanged():
    b, c = backend([], status=500, body="x", api_mode="chat_completions")
    with pytest.raises(BackendError):
        b.complete("P", "T")
    assert c.sent[0]["url"].endswith("/chat/completions")


def siwc_backend(lines, status=200, body=""):
    keystore.put(siwc.CLIENT_KEY, "oaiapp_1")
    keystore.put(siwc.ACCESS_KEY, TOKEN, limit=siwc.TOKEN_LEN)
    keystore.put(siwc.REFRESH_KEY, "rt-" + "x" * 100, limit=siwc.TOKEN_LEN)
    keystore.put(siwc.EXPIRES_KEY, str(int(time.time() + 3000)))
    c = FakeClient(lines, status, body)
    return ChatGPTBackend("chatgpt", BackendConfig(
        kind="openai", model="gpt-6.2-sol", auth="siwc", api_mode="responses"), client=c), c


def test_siwc_reads_bearer_at_call_time_and_bills_plan(caplog):
    caplog.set_level(logging.DEBUG)
    b, c = siwc_backend(TEXT)
    r = b.complete("P", "T", temperature=0.3)
    assert c.headers[0]["Authorization"] == f"Bearer {TOKEN}"
    assert c.sent[0]["url"] == "https://api.openai.com/v1/responses"
    assert "temperature" not in c.sent[0]["json"]
    assert b.cfg.billing == "plan"
    assert b.login() == {"logged_in": True, "plan": None}
    assert TOKEN not in caplog.text and TOKEN not in json.dumps(r.raw) and TOKEN not in r.text


def test_siwc_without_login_is_not_logged_in():
    c = FakeClient(TEXT)
    b = ChatGPTBackend("chatgpt", BackendConfig(
        kind="openai", model="gpt-6.2-sol", auth="siwc", api_mode="responses"), client=c)
    with pytest.raises(NotLoggedIn):
        b.complete("P", "T")
    assert c.sent == []


def test_cap_error_before_stream_is_plan_limit():
    body = json.dumps({"error": {"message": "usage limit reached", "type": "usage_limit",
                                 "code": "subscription_sharing_usage_limit_exceeded"}})
    b, _ = siwc_backend([], status=429, body=body)
    with pytest.raises(PlanLimit) as e:
        b.complete("P", "T")
    assert "chatgpt.com/settings/usage" in str(e.value) and TOKEN not in str(e.value)


def test_cap_error_mid_stream_is_plan_limit():
    b, _ = siwc_backend(TEXT[:-3] + ev({"type": "response.failed", "response": {"status": "failed", "error": {
        "code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}}))
    with pytest.raises(PlanLimit):
        b.complete("P", "T")


def test_siwc_401_is_not_logged_in():
    body = json.dumps({"error": {"message": "invalid user", "code": "subscription_sharing_invalid_user"}})
    b, _ = siwc_backend([], status=401, body=body)
    with pytest.raises(NotLoggedIn):
        b.complete("P", "T")


def test_detail_body_is_backend_error():
    b, _ = siwc_backend([], status=503, body=json.dumps({"detail": "direct routing unavailable"}))
    with pytest.raises(BackendError, match="direct routing unavailable") as e:
        b.complete("P", "T")
    assert not isinstance(e.value, (PlanLimit, NotLoggedIn))
