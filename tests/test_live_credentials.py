from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from agent.channel.telegram import API, HttpTransport, TransportError
from agent.config import BackendConfig
from agent.models.anthropic import AnthropicBackend

ROOT = Path(__file__).resolve().parents[1]


def anthropic_backends() -> dict[str, BackendConfig]:
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    return {n: BackendConfig.model_validate(b) for n, b in raw["backends"].items()
            if b.get("kind") == "anthropic"}


def exercise_telegram(transport) -> None:
    me = transport._call("getMe", {})  # noqa: SLF001
    assert me.get("is_bot") is True and me.get("username"), me
    assert isinstance(transport.get_updates(offset=0, timeout=0), list)
    with pytest.raises(TransportError):
        transport._call("bucephalusNoSuchMethod", {})  # noqa: SLF001


def exercise_anthropic(backend) -> None:
    got: list[str] = []
    stamps: list[float] = []
    resp = backend.complete("Reply with exactly one word: pong.", "ping",
                            on_chunk=lambda t: (got.append(t), stamps.append(time.time())))
    done = time.time()
    assert got, "no text reached the surface while the turn ran"
    assert "".join(got) == resp.text and resp.text.strip(), (got, resp.text)
    assert stamps[0] <= done
    assert resp.usage.input_tokens > 0 and resp.usage.output_tokens > 0, resp.usage
    assert resp.raw.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens"), resp.raw
    assert str(resp.raw.get("model", "")).startswith(backend.model), resp.raw


def need(var: str, what: str) -> str:
    value = os.environ.get(var)
    if not value:
        pytest.skip(f"{var} is not set: {what} stays UNVERIFIED (D26)")
    return value


@pytest.mark.live
@pytest.mark.network
def test_telegram_transport_live():
    exercise_telegram(HttpTransport(need("BUCEPHALUS_TELEGRAM_TOKEN", "the live Telegram path"),
                                    base=os.environ.get("BUCEPHALUS_TELEGRAM_API_BASE", API)))


@pytest.mark.live
@pytest.mark.network
@pytest.mark.parametrize("name", sorted(anthropic_backends()))
def test_anthropic_streaming_live(name):
    need("ANTHROPIC_API_KEY", "the Anthropic adapter")
    exercise_anthropic(AnthropicBackend(name, anthropic_backends()[name]))


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if self.command == "POST" else None
        self.server.requests.append((self.path, body))
        status, ctype, payload = self.server.respond(self.path, body)
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def fake_server():
    servers: list = []

    def start(respond):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.respond, srv.requests = respond, []
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def telegram_api(path: str, body: dict):
    method = path.rsplit("/", 1)[-1]
    result = {"getMe": {"id": 1, "is_bot": True, "username": "fake_bot"},
              "getUpdates": []}.get(method)
    ok = result is not None and path.startswith("/botfake-token/")
    return 200, "application/json", json.dumps(
        {"ok": ok, "result": result, "description": "fake: not found"}).encode()


def test_the_telegram_body_against_a_fake_api(fake_server):
    srv, base = fake_server(telegram_api)
    exercise_telegram(HttpTransport("fake-token", base=base))
    assert [p.rsplit("/", 1)[-1] for p, _ in srv.requests] == [
        "getMe", "getUpdates", "bucephalusNoSuchMethod"]
    assert srv.requests[1][1] == {"offset": 0, "timeout": 0}, "a live poll confirms nothing"


def _sse(model: str, pieces: list[str]) -> bytes:
    def ev(kind: str, data: dict) -> str:
        return f"event: {kind}\ndata: {json.dumps(data)}\n\n"

    out = [ev("message_start", {"type": "message_start", "message": {
        "id": "msg_fake", "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 1}}}),
        ev("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}})]
    out += [ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta", "text": p}})
            for p in pieces]
    out += [ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ev("message_delta", {"type": "message_delta",
                                 "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                 "usage": {"output_tokens": 2}}),
            ev("message_stop", {"type": "message_stop"})]
    return "".join(out).encode()


LISTED = [("claude-opus-5", "2026-03-01"), ("claude-opus-5-5", "2026-10-01"),
          ("claude-sonnet-5", "2026-04-01"), ("claude-sonnet-5-5", "2026-10-15")]


def anthropic_api(path: str, body: dict | None):
    if body is None and path.startswith("/v1/models"):
        data = [{"type": "model", "id": i, "display_name": i, "created_at": f"{d}T00:00:00Z"} for i, d in LISTED]
        return 200, "application/json", json.dumps(
            {"data": data, "has_more": False, "first_id": data[0]["id"], "last_id": data[-1]["id"]}).encode()
    if not path.startswith("/v1/messages") or not body.get("stream"):
        return 400, "application/json", json.dumps({"type": "error", "error": {
            "type": "invalid_request_error", "message": "fake: streaming only"}}).encode()
    return 200, "text/event-stream", _sse(body["model"], ["po", "ng"])


@pytest.mark.parametrize("name", sorted(anthropic_backends()))
def test_the_anthropic_body_against_a_fake_api(fake_server, monkeypatch, name):
    srv, base = fake_server(anthropic_api)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    from agent.models import tiers

    tiers.forget()
    exercise_anthropic(AnthropicBackend(name, anthropic_backends()[name]))
    tiers.forget()
    (models, _), (_, body) = srv.requests
    assert models.startswith("/v1/models")
    assert body["model"] == {"cloud": "claude-opus-5-5", "review": "claude-sonnet-5-5"}[name] and body["stream"] is True
    assert "tool_choice" not in body and body.get("thinking", {"type": "adaptive"}) == {"type": "adaptive"}
    assert body["output_config"]["effort"] == anthropic_backends()[name].effort
