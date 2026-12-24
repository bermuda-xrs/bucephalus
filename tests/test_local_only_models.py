from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent import profiles
from agent.config import BackendConfig, Config
from agent.models.base import BackendError, Retryable
from agent.models.registry import build_backend


@pytest.fixture
def server():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            srv.asked.append((self.path, body["model"]))
            if self.path == "/api/show":
                self.answer(srv.show_status, srv.show)
            elif self.path == "/api/chat":
                self.answer(200, {"message": {"content": "hello"}, "done": True})
            else:
                self.answer(200, None)

        def answer(self, status, body):
            raw = json.dumps(body).encode() if body is not None else b"\n".join([
                b'data: {"choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}', b"data: [DONE]", b""])
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.asked, srv.show, srv.show_status = [], {}, 200
    srv.url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _enforce(model, profile, **kw):
    kw = {"kind": "ollama", "endpoint": "http://127.0.0.1:9", "trust_tier": "local", **kw}
    return profiles.enforce(Config(backends={"cloud": BackendConfig(model=model, **kw)}), profile, env={})


CLOUD = ["gpt-oss:120b-cloud", "glm-4.6:cloud", "someone/model:CLOUD"]


@pytest.mark.parametrize("model", CLOUD)
@pytest.mark.parametrize("how", [{}, {"kind": "openai", "endpoint": None, "base_url": "http://127.0.0.1:9/v1"}])
def test_a_model_with_a_cloud_tag_is_refused_when_only_local_models_are_allowed(model, how):
    with pytest.raises(profiles.ProfileViolation, match="cloud"):
        _enforce(model, "local", **how)
    assert _enforce(model, "mixed", **how)["cloud_backends"] == ["cloud"], "normal use stays allowed"


@pytest.mark.parametrize("model", ["granite4.1:3b", "cloud", "mock-cloud", "cloud:3b", "nimbus:3b-cloudy"])
def test_a_model_that_only_sounds_like_the_cloud_is_local(model):
    assert _enforce(model, "local")["cloud_backends"] == []


def _use(ctx, server, profile, **kw):
    cfg = BackendConfig(**{"kind": "ollama", "model": "mine:latest", "endpoint": server.url, "trust_tier": "local",
                           "model_server": "ollama", **kw})
    ctx.backends["cloud"], ctx.config.profile = build_backend("cloud", cfg), profile


WAYS = [{}, {"kind": "openai"}]


@pytest.mark.parametrize("way", WAYS)
def test_a_renamed_cloud_model_gets_no_prompt_when_only_local_models_are_allowed(ctx, task, server, way):
    if way:
        way = {**way, "endpoint": None, "base_url": server.url + "/v1"}
    server.show = {"remote_model": "gpt-oss:120b", "remote_host": "https://ollama.com:443"}
    _use(ctx, server, "local", **way)
    with pytest.raises(BackendError, match="ollama.com") as e:
        ctx.call_model(task, "cloud", "step", prefix="p", tail="t")
    assert not isinstance(e.value, Retryable) and {p for p, _ in server.asked} == {"/api/show"}
    _use(ctx, server, "mixed", **way)
    assert ctx.call_model(task, "cloud", "step", prefix="p", tail="t").text == "hello"


def test_a_model_on_this_machine_is_called(ctx, task, server):
    _use(ctx, server, "local")
    assert ctx.call_model(task, "cloud", "step", prefix="p", tail="t").text == "hello"


def test_a_server_that_does_not_say_where_the_model_runs_gets_no_prompt(ctx, task, server):
    server.show_status = 500
    ctx.config.limits.max_retries = 0
    _use(ctx, server, "local")
    with pytest.raises(BackendError):
        ctx.call_model(task, "cloud", "step", prefix="p", tail="t")
    assert {p for p, _ in server.asked} == {"/api/show"}


def test_the_console_does_not_switch_to_a_cloud_model_when_only_local_models_are_allowed(ctx, workspace, server):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    _use(ctx, server, "local")
    app = create_app(ctx)
    api = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    for path in ("/models/select", "/models/run"):
        r = api.post(path, json={"model": "gpt-oss:120b-cloud"})
        assert r.status_code == 409 and "local" in r.json()["detail"], path
    assert ctx.backends["cloud"].cfg.model == "mine:latest" and server.asked == []
