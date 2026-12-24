from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.config import BackendConfig
from agent.control.server import create_app
from agent.models import local

UI = (Path(__file__).resolve().parents[1] / "src" / "agent" / "control" / "ui.js").read_text(encoding="utf-8")
HTML = (Path(__file__).resolve().parents[1] / "src" / "agent" / "control" / "ui.html").read_text(encoding="utf-8")


class FakeOllama:
    def __init__(self):
        self.installed = ["granite4.1:3b", "granite4.1:8b"]
        self.loaded: dict[str, str] = {}
        self.context_length = 16384
        self.generated: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send({"models": [{"name": m, "size": 2_000_000_000} for m in outer.installed]})
                elif self.path == "/api/ps":
                    self._send({"models": [{"name": m, "size": 3_000_000_000, "expires_at": e,
                                           "context_length": outer.context_length}
                                           for m, e in outer.loaded.items()]})
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.generated.append(body)
                if body.get("keep_alive") in (0, "0"):
                    outer.loaded.pop(body["model"], None)
                else:
                    outer.loaded[body["model"]] = "2026-10-08T12:00:00Z"
                self._send({"done": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = FakeOllama()
    yield f
    f.close()


@pytest.fixture
def api(ctx, workspace, fake):
    from agent.models.ollama import OllamaBackend

    cfg = BackendConfig(kind="ollama", model="granite4.1:3b", endpoint=fake.endpoint, model_server="ollama")
    ctx.config.backends["cloud"] = cfg
    ctx.backends["cloud"] = OllamaBackend("cloud", cfg)
    rcfg = BackendConfig(kind="ollama", model="granite4.1:3b", endpoint=fake.endpoint, model_server="ollama")
    ctx.config.backends["review"] = rcfg
    ctx.backends["review"] = OllamaBackend("review", rcfg)
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    c.headers["Authorization"] = "Bearer " + app.state.token
    return c


def test_the_console_lists_installed_and_running_models(api, fake):
    fake.loaded["granite4.1:8b"] = "2026-10-08T12:00:00Z"
    d = api.get("/models").json()
    srv = next(s for s in d["servers"] if s["endpoint"] == fake.endpoint)
    assert srv["up"] and [m["name"] for m in srv["installed"]] == fake.installed
    assert [m["name"] for m in srv["loaded"]] == ["granite4.1:8b"]
    assert d["executor"] == {"slot": "cloud", "model": "granite4.1:3b", "endpoint": fake.endpoint, "local": True}


def test_run_model_loads_it_and_keeps_it_warm(api, fake):
    r = api.post("/models/run", json={"model": "granite4.1:8b"})
    assert r.status_code == 200, r.text
    assert fake.generated[-1]["model"] == "granite4.1:8b" and fake.generated[-1]["keep_alive"] == "30m"
    assert "granite4.1:8b" in fake.loaded
    assert api.post("/models/unload", json={"model": "granite4.1:8b"}).status_code == 200
    assert "granite4.1:8b" not in fake.loaded


def test_a_model_is_loaded_at_the_window_it_will_be_asked_for(fake, tmp_path):
    local.run(fake.endpoint, "granite4.1:8b", tmp_path, 8192)
    assert fake.generated[-1]["options"] == {"num_ctx": 8192}
    local.run(fake.endpoint, "granite4.1:3b", tmp_path)
    assert "options" not in fake.generated[-1]


def test_a_cold_load_that_fails_once_is_tried_again(fake, tmp_path, monkeypatch):
    import httpx

    real, calls = httpx.post, []

    def flaky(url, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ReadTimeout("loading")
        return real(url, **kw)

    monkeypatch.setattr(httpx, "post", flaky)
    assert local.run(fake.endpoint, "granite4.1:8b", tmp_path)["loaded"] and len(calls) == 2


def test_a_load_that_fails_twice_is_reported(fake, tmp_path, monkeypatch):
    import httpx
    import pytest

    def down(url, **kw):
        raise httpx.ReadTimeout("loading")

    monkeypatch.setattr(httpx, "post", down)
    with pytest.raises(httpx.ReadTimeout):
        local.run(fake.endpoint, "granite4.1:8b", tmp_path)


def test_a_model_that_is_not_installed_is_refused(api, fake):
    r = api.post("/models/run", json={"model": "llama-giant:405b"})
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
    assert not fake.generated


def test_selecting_a_model_changes_what_the_next_task_runs_on(api, ctx, fake):
    r = api.post("/models/select", json={"model": "granite4.1:8b"})
    assert r.status_code == 200, r.text
    assert ctx.backends["cloud"].model == "granite4.1:8b" and ctx.backends["cloud"].cfg.model == "granite4.1:8b"
    assert api.get("/models").json()["executor"]["model"] == "granite4.1:8b"
    assert api.post("/models/select", json={"model": "nope:1b"}).status_code == 400


def test_the_model_is_not_switched_under_a_running_task(api, monkeypatch):
    import agent.control.server as srv

    class Alive:
        def is_alive(self):
            return True

    monkeypatch.setitem(srv._runs, "t_busy", Alive())
    r = api.post("/models/select", json={"model": "granite4.1:8b"})
    assert r.status_code == 409


def test_the_users_own_ollama_is_never_managed(ctx):
    cfg = BackendConfig(kind="ollama", model="m", endpoint="http://localhost:11434", model_server="ollama")
    with pytest.raises(local.Refused, match="11434"):
        local.guard("http://localhost:11434", [cfg])
    with pytest.raises(local.Refused, match="11434"):
        local.guard("http://127.0.0.1:11434", [cfg])
    with pytest.raises(local.Refused, match="not a model server"):
        local.guard("http://127.0.0.1:11435", [cfg])


def test_a_stopped_server_is_started_like_ollama_serve_ps1(monkeypatch, tmp_path):
    started = {}

    class P:
        pid = 4242

        def poll(self):
            return None

    def popen(argv, **kw):
        started.update(argv=argv, env=kw["env"])
        return P()

    monkeypatch.setattr(local.shutil, "which", lambda name: "C:/ollama/ollama.exe")
    monkeypatch.setattr(local.subprocess, "Popen", popen)
    ups = iter([False, False, True])
    monkeypatch.setattr(local, "is_up", lambda endpoint: next(ups))
    monkeypatch.setattr(local.proc, "kill_tree", lambda pid, **kw: started.setdefault("killed", pid))
    (tmp_path / "ollama-models").mkdir()
    local.start_server("http://127.0.0.1:11435", tmp_path / "project")
    env = started["env"]
    assert started["argv"] == ["C:/ollama/ollama.exe", "serve"]
    assert env["OLLAMA_HOST"] == "127.0.0.1:11435" and env["OLLAMA_KEEP_ALIVE"] == "30m"
    assert env["OLLAMA_CONTEXT_LENGTH"] == "16384"
    assert Path(env["OLLAMA_MODELS"]) == tmp_path / "ollama-models"
    local.stop_owned()
    assert started["killed"] == 4242


def test_the_composer_has_a_model_picker_and_a_run_button():
    assert 'id="modelPick"' in HTML and 'data-action="runModel"' in HTML
    assert '"/models/run"' in UI and '"/models/select"' in UI


def test_only_a_declared_model_server_is_managed():
    plain = BackendConfig(kind="ollama", model="m", endpoint="http://127.0.0.1:11435")
    over_v1 = BackendConfig(kind="openai", model="m", base_url="http://127.0.0.1:11435/v1", model_server="ollama")
    assert local.server_of(plain) is None
    assert local.server_of(over_v1) == "http://127.0.0.1:11435"
    assert local.endpoints([plain, over_v1]) == ["http://127.0.0.1:11435"]


def test_a_backend_without_a_model_server_has_no_run_button(api, ctx):
    ctx.backends["cloud"].cfg.model_server = None
    assert api.get("/models").json()["executor"]["local"] is False
    r = api.post("/models/run", json={"model": "granite4.1:3b"})
    assert r.status_code == 400 and "model_server: ollama" in r.json()["detail"]
    assert "model_server: ollama" in UI[UI.index("async function loadModels("):UI.index("async function runModel(")]


def _window(api, ctx, usable):
    ctx.backends["cloud"].cfg.usable_context_window = usable


def test_a_server_window_smaller_than_the_configured_one_is_reported(api, ctx, fake):
    _window(api, ctx, 16384)
    fake.context_length = 4096
    fake.loaded["granite4.1:3b"] = "2026-10-08T12:00:00Z"
    ex = api.get("/models").json()["executor"]
    assert ex["window"] == {"server": 4096, "configured": 16384}
    assert "4096" in ex["warning"] and "16384" in ex["warning"]


def test_a_matching_or_unknown_window_raises_no_warning(api, ctx, fake):
    _window(api, ctx, 16384)
    assert "warning" not in api.get("/models").json()["executor"]
    fake.loaded["granite4.1:3b"] = "2026-10-08T12:00:00Z"
    assert "warning" not in api.get("/models").json()["executor"]
    fake.context_length = 32768
    assert "warning" not in api.get("/models").json()["executor"]


def test_run_model_says_when_the_window_is_smaller(api, ctx, fake):
    _window(api, ctx, 16384)
    fake.context_length = 4096
    r = api.post("/models/run", json={"model": "granite4.1:3b"}).json()
    assert "4096" in r["warning"]


def test_the_users_port_is_never_started_whoever_asks(monkeypatch, tmp_path):
    monkeypatch.setattr(local, "is_up", lambda endpoint: False)
    monkeypatch.setattr(local.shutil, "which", lambda name: "C:/ollama/ollama.exe")
    monkeypatch.setattr(local.subprocess, "Popen", lambda *a, **k: pytest.fail("started a server on the user's port"))
    for url in ("http://127.0.0.1:11434", "http://localhost"):
        with pytest.raises(local.Refused, match="user's own"):
            local.start_server(url, tmp_path)


def test_the_reviewer_is_listed_apart_from_the_executor(api, fake):
    d = api.get("/models").json()
    assert d["reviewer"] == {"slot": "review", "model": "granite4.1:3b", "endpoint": fake.endpoint, "local": True}


def test_selecting_the_reviewer_model_leaves_the_executor_alone(api, ctx):
    r = api.post("/models/select", json={"model": "granite4.1:8b", "slot": "review"})
    assert r.status_code == 200, r.text
    assert ctx.backends["review"].cfg.model == "granite4.1:8b" and ctx.config.backends["review"].model == "granite4.1:8b"
    assert ctx.backends["cloud"].cfg.model == "granite4.1:3b"
    assert api.get("/models").json()["reviewer"]["model"] == "granite4.1:8b"


def test_the_reviewer_model_is_not_switched_under_a_running_task(api, ctx, monkeypatch):
    import agent.control.server as srv

    class Alive:
        def is_alive(self):
            return True

    monkeypatch.setitem(srv._runs, "t_busy", Alive())
    assert api.post("/models/select", json={"model": "granite4.1:8b", "slot": "review"}).status_code == 409
    assert ctx.backends["review"].cfg.model == "granite4.1:3b"


def test_an_uninstalled_reviewer_model_is_refused(api, ctx):
    assert api.post("/models/select", json={"model": "nope:1b", "slot": "review"}).status_code == 400
    assert ctx.backends["review"].cfg.model == "granite4.1:3b"


def test_no_reviewer_is_listed_when_none_is_configured(api, ctx):
    del ctx.backends["review"]
    assert api.get("/models").json()["reviewer"] is None


def test_the_models_page_offers_the_reviewer_pick_with_its_slot_on_its_own_line():
    block = UI[UI.index("async models()"):]
    block = block[:block.index("\n  async ")]
    assert "useReviewer" in block and "Reviewer" in block
    assert "slot: MODELS.reviewer.slot" in UI


class _NoCalls:
    def __getattr__(self, name):
        pytest.fail(f"the fake client was used: {name}")


@pytest.mark.parametrize("endpoint", [None, "http://localhost:11434", "http://127.0.0.1:11434/"])
def test_the_ollama_backend_never_calls_the_users_port(endpoint):
    from agent.models.base import BackendError
    from agent.models.ollama import OllamaBackend

    b = OllamaBackend("local", BackendConfig(kind="ollama", model="m", endpoint=endpoint), client=_NoCalls())
    with pytest.raises(BackendError, match="user's own"):
        b.complete("P", "t")
    assert b.available() is False


@pytest.mark.parametrize("call", [lambda e: local.is_up(e), lambda e: local.unload(e, "m")], ids=["is_up", "unload"])
def test_is_up_and_unload_never_touch_the_users_port(call, monkeypatch):
    monkeypatch.setattr(local.httpx, "get", lambda *a, **k: pytest.fail("asked the user's Ollama"))
    monkeypatch.setattr(local.httpx, "post", lambda *a, **k: pytest.fail("asked the user's Ollama"))
    with pytest.raises(local.Refused, match="user's own"):
        call("http://localhost:11434")


class SlowServer:
    def __init__(self, monkeypatch):
        self.started, self.up, self.pid = 0, False, 4242
        monkeypatch.setattr(local.shutil, "which", lambda n: "ollama")
        monkeypatch.setattr(local, "is_up", lambda e: self.up)
        monkeypatch.setattr(local.subprocess, "Popen", self)
        monkeypatch.setattr(local, "_owned", {})

    def __call__(self, *a, **kw):
        self.started += 1
        return self

    def poll(self):
        return None


def test_a_slow_server_is_waited_for_not_started_again(monkeypatch, tmp_path):
    s = SlowServer(monkeypatch)
    with pytest.raises(local.Refused, match="did not start"):
        local.start_server("http://127.0.0.1:11999", tmp_path, wait_s=0.1)
    with pytest.raises(local.Refused, match="did not start"):
        local.start_server("http://127.0.0.1:11999", tmp_path, wait_s=0.1)
    s.up = True
    local.start_server("http://127.0.0.1:11999", tmp_path, wait_s=0.1)
    assert s.started == 1


def test_two_starts_at_once_start_one_server(monkeypatch, tmp_path):
    s = SlowServer(monkeypatch)
    runs = [threading.Thread(target=local.start_server, args=("http://127.0.0.1:11999", tmp_path)) for _ in range(4)]
    for t in runs:
        t.start()
    time.sleep(0.5)
    s.up = True
    for t in runs:
        t.join(10)
    assert s.started == 1


def test_a_server_that_died_is_started_again(monkeypatch, tmp_path):
    s = SlowServer(monkeypatch)
    s.poll = lambda: 1
    for _ in range(2):
        with pytest.raises(local.Refused):
            local.start_server("http://127.0.0.1:11999", tmp_path, wait_s=0.1)
    assert s.started == 2
