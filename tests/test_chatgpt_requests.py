from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent import keystore, siwc  # noqa: E402
from agent.models.base import BackendError, NotLoggedIn, PlanLimit, Retryable  # noqa: E402

import test_openai_compat as chat  # noqa: E402
import test_openai_responses as resp  # noqa: E402

UNAVAILABLE = (
    "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
)


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")


def test_chatgpt_omits_max_output_tokens_and_an_api_key_keeps_it():
    b, c = resp.siwc_backend(resp.TEXT)
    b.complete("P", "T", max_tokens=100, temperature=0.3)
    body = c.sent[0]["json"]
    assert "max_output_tokens" not in body
    assert "temperature" not in body
    assert "parallel_tool_calls" not in body

    b, c = resp.backend(resp.TEXT)
    b.complete("P", "T", max_tokens=100)
    assert c.sent[0]["json"]["max_output_tokens"] == b.cfg.max_output_tokens


def test_responses_tools_are_serial_and_not_strict():
    b, c = resp.backend(resp.CALL)
    b.complete("P", "T", tools=resp.TOOLS)
    body = c.sent[0]["json"]
    assert body["parallel_tool_calls"] is False
    assert body["tools"] == [{"type": "function", "name": "read_file", "description": "read",
                              "parameters": resp.TOOLS[0]["input_schema"], "strict": False}]

    b, c = resp.siwc_backend(resp.CALL)
    b.complete("P", "T", tools=resp.TOOLS, max_tokens=100)
    body = c.sent[0]["json"]
    assert "max_output_tokens" not in body
    assert body["parallel_tool_calls"] is False
    assert body["tools"][0]["strict"] is False

    b, c = chat.backend(chat.TEXT_STREAM)
    b.complete("s", "u", resp.TOOLS, 64, 0.0)
    assert c.sent[0]["url"].endswith("/chat/completions")
    assert "parallel_tool_calls" not in c.sent[0]["json"]


def test_user_not_eligible_is_not_retried():
    body = json.dumps({"error": {"message": "no", "code": "subscription_sharing_user_not_eligible"}})
    b, _ = resp.siwc_backend([], status=403, body=body)
    with pytest.raises(BackendError, match="account, workspace or its policy") as e:
        b.complete("P", "T")
    assert not isinstance(e.value, (Retryable, PlanLimit, NotLoggedIn))
    assert resp.TOKEN not in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) == resp.TOKEN


@pytest.mark.parametrize("code", UNAVAILABLE)
def test_plan_unavailable_is_retryable_until_text_has_arrived(code):
    failed = {"type": "response.failed", "response": {"status": "failed", "error": {
        "code": code, "message": "busy"}}}
    b, _ = resp.siwc_backend(resp.ev(failed))
    with pytest.raises(Retryable) as e:
        b.complete("P", "T")
    assert not isinstance(e.value, NotLoggedIn) and resp.TOKEN not in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) == resp.TOKEN

    b, _ = resp.siwc_backend([], status=503, body=json.dumps(
        {"error": {"message": "busy", "code": code}}))
    with pytest.raises(Retryable) as e:
        b.complete("P", "T")
    assert not isinstance(e.value, NotLoggedIn) and resp.TOKEN not in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) == resp.TOKEN

    b, _ = resp.siwc_backend(resp.TEXT[:-3] + resp.ev(failed))
    with pytest.raises(BackendError) as e:
        b.complete("P", "T")
    assert not isinstance(e.value, Retryable)
    assert not isinstance(e.value, NotLoggedIn) and resp.TOKEN not in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) == resp.TOKEN


def test_unsupported_capability_names_the_param_and_is_not_retried():
    body = json.dumps({"error": {"message": "no", "type": "invalid_request_error",
                                 "code": "subscription_sharing_unsupported_capability",
                                 "param": "temperature"}})
    b, _ = resp.siwc_backend([], status=400, body=body)
    with pytest.raises(BackendError, match="unsupported capability") as e:
        b.complete("P", "T")
    assert "temperature" in str(e.value)
    assert not isinstance(e.value, Retryable)
    assert resp.TOKEN not in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) == resp.TOKEN
