from __future__ import annotations

import json

import httpx
import pytest

from agent import retries
from agent.config import BackendConfig
from agent.models.base import BackendError
from agent.models.ollama import OllamaBackend

DONE = [json.dumps({"message": {"content": "hel"}}), json.dumps({"message": {"content": "lo"}}),
        json.dumps({"done": True, "eval_count": 2, "prompt_eval_count": 5})]


class Stream:
    def __init__(self, lines, fail_after=None):
        self.lines, self.fail_after = lines, fail_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        return None

    def iter_lines(self):
        for i, line in enumerate(self.lines):
            if self.fail_after is not None and i == self.fail_after:
                raise httpx.ReadError("[WinError 10054] An existing connection was forcibly closed by the remote host")
            yield line


class Client:
    def __init__(self, plan):
        self.plan, self.calls = list(plan), 0

    def stream(self, method, url, **kw):
        self.calls += 1
        step = self.plan.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _b(client):
    return OllamaBackend("t", BackendConfig(kind="ollama", model="m", endpoint="http://127.0.0.1:9"), client=client)


@pytest.fixture
def call(ctx, task):
    ctx.config.limits.max_retries = 1
    return lambda client, **kw: ctx.call_model(task, _b(client), "step", prefix="p", tail="t", **kw)


def test_a_connection_dropped_before_any_token_is_tried_once_more(monkeypatch, call):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = Client([httpx.ConnectError("refused"), Stream(DONE)])
    r = call(c)
    assert r.text == "hello" and c.calls == 2


def test_a_reset_before_the_first_token_is_retried_too(monkeypatch, call):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = Client([Stream(DONE, fail_after=0), Stream(DONE)])
    assert call(c).text == "hello" and c.calls == 2


def test_a_drop_after_tokens_streamed_is_not_retried(monkeypatch, call):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = Client([Stream(DONE, fail_after=1), Stream(DONE)])
    with pytest.raises(BackendError):
        call(c, on_chunk=lambda s: None)
    assert c.calls == 1


def test_it_is_tried_once_only(monkeypatch, call):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = Client([httpx.ConnectError("x"), httpx.ConnectError("y"), Stream(DONE)])
    with pytest.raises(BackendError):
        call(c)
    assert c.calls == 2


def _answering(*answers):
    seen = []

    def answer(req):
        seen.append(json.loads(req.content))
        status, *headers = answers[len(seen) - 1]
        return httpx.Response(status, headers=dict(*headers), text="\n".join(DONE) if status == 200 else '{"error": "server busy"}')

    return httpx.Client(transport=httpx.MockTransport(answer)), seen


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_busy_server_is_asked_again_and_the_user_is_told(monkeypatch, ctx, task, call, status):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    client, seen = _answering((status, {"Retry-After": "7"}), (200,))
    assert call(client).text == "hello" and len(seen) == 2
    [told] = [r["text"] for r in retries.recent(ctx, 0)]
    assert str(status) in told and "server busy" in told and "retry 1 of 1" in told
    assert 7.0 in slept, "the server says how long to wait"
    assert str(status) in seen[1]["messages"][1]["content"], "the model is told about the failed attempt"


def test_a_server_that_stays_busy_is_asked_no_more_than_the_limit_allows(monkeypatch, call):
    monkeypatch.setattr("time.sleep", lambda s: None)
    client, seen = _answering((503,), (503,), (200,))
    with pytest.raises(BackendError, match="503"):
        call(client)
    assert len(seen) == 2


@pytest.mark.parametrize("status", [400, 401, 404])
def test_any_other_error_status_is_not_retried(monkeypatch, call, status):
    monkeypatch.setattr("time.sleep", lambda s: None)
    client, seen = _answering((status,), (200,))
    with pytest.raises(BackendError, match=str(status)):
        call(client)
    assert len(seen) == 1
