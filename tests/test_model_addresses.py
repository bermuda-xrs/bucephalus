from __future__ import annotations

import json

import httpx
import pytest

from agent import retries
from agent.config import BackendConfig
from agent.models import local
from agent.models.base import BackendError
from agent.models.registry import build_backend
from agent.models.stall import StallWatch

ADDRESS = "http://bob:hunter2pw@127.0.0.1:9/v1?api_key=abc123xyz"
SECRETS = ("bob", "hunter2pw", "abc123xyz")
KINDS = [{"kind": "ollama", "endpoint": ADDRESS}, {"kind": "openai", "base_url": ADDRESS},
         {"kind": "openai", "base_url": ADDRESS, "api_mode": "responses"}]


def clean(text):
    text = str(text)
    assert not [s for s in SECRETS if s in text], text
    return text


def _backend(way, answer):
    b = build_backend("cloud", BackendConfig(model="m", trust_tier="local", **way))
    b._client = httpx.Client(transport=httpx.MockTransport(answer))
    return b


def _breaks(req):
    raise httpx.ConnectError(f"no route to {req.url}")


def _slow(req):
    raise httpx.ReadTimeout(f"no answer from {req.url}")


ANSWERS = [_breaks, _slow, lambda r: httpx.Response(404, text="no such model"), lambda r: httpx.Response(503, text="busy"),
           lambda r: httpx.Response(200, text="")]


@pytest.mark.parametrize("way", KINDS)
@pytest.mark.parametrize("answer", ANSWERS, ids=["refused", "slow", "404", "503", "empty"])
def test_an_error_names_the_server_without_the_password_in_its_address(ctx, task, monkeypatch, way, answer):
    monkeypatch.setattr("time.sleep", lambda s: None)
    ctx.config.limits.max_retries = 1
    ctx.backends["cloud"] = _backend(way, answer)
    with pytest.raises(Exception) as e:  # noqa: PT011
        ctx.call_model(task, "cloud", "step", prefix="p", tail="t")
    assert "127.0.0.1:9" in clean(e.value)
    clean([r["text"] for r in retries.recent(ctx, 0)])
    clean([r[0] for r in ctx.conn.execute("SELECT payload_json FROM events")])


def test_only_the_name_the_password_and_the_query_are_left_out():
    from agent.models.base import bare

    assert bare(ADDRESS) == "http://127.0.0.1:9/v1"
    assert bare("http://127.0.0.1:9/v1") == "http://127.0.0.1:9/v1"
    assert bare(f"failed at {ADDRESS}: write to a@b.example?") == "failed at http://127.0.0.1:9/v1 write to a@b.example?"
    assert bare("'https://k:p@h.example:8/x?token=1'") == "'https://h.example:8/x'"
    assert bare("http://k:p@[::1]:8/x") == "http://[::1]:8/x"
    assert bare("http://k:p@ss@h.example/x") == "http://h.example/x"


def test_a_long_text_of_almost_addresses_is_read_in_a_moment():
    import time

    from agent.models.base import bare

    t0 = time.monotonic()
    for part in ("://", "a", "://a", "://a@", "://a?"):
        bare(part * 60_000)
    assert time.monotonic() - t0 < 10


def test_the_models_page_the_config_page_and_the_harness_card_leave_the_password_out(ctx, workspace, monkeypatch):
    from fastapi.testclient import TestClient

    from agent.card import harness_card
    from agent.control import config_page
    from agent.control.server import create_app

    def down(url, **kw):
        raise httpx.ConnectError(f"no route to {url}")

    monkeypatch.setattr(httpx, "get", down)
    monkeypatch.setattr(httpx, "post", down)
    cfg = BackendConfig(kind="openai", model="m", base_url=ADDRESS.split("?")[0], trust_tier="local", model_server="ollama")
    ctx.config.backends["cloud"] = cfg
    ctx.backends["cloud"] = build_backend("cloud", cfg)
    app = create_app(ctx)
    api = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    got = json.loads(clean(api.get("/models").text))
    assert got["executor"]["endpoint"] == got["servers"][0]["endpoint"] == "http://127.0.0.1:9"
    assert "http://127.0.0.1:9/v1" in clean(json.dumps(config_page.view(ctx)))
    clean(json.dumps(harness_card(ctx)))
    r = api.post("/models/select", json={"model": "x"})
    assert r.status_code == 400 and "127.0.0.1:9" in clean(r.text)


def test_a_model_server_that_cannot_be_started_is_named_without_the_password(tmp_path, monkeypatch):
    monkeypatch.setattr(local, "is_up", lambda e: False)
    for act in (lambda: local.start_server("http://bob:hunter2pw@far.example:9", tmp_path),
                lambda: local.guard("http://bob:hunter2pw@far.example:9", [])):
        with pytest.raises(local.Refused) as e:
            act()
        assert "far.example:9" in clean(e.value)


def test_a_stall_is_told_without_the_password():
    w = StallWatch("k")
    clean(w.timeout_as_stall(ADDRESS, httpx.ReadTimeout(f"at {ADDRESS}"), 0.0))
    assert "127.0.0.1:9" in clean(BackendError(f"at {ADDRESS}"))


def test_a_config_that_is_refused_is_explained_without_the_password():
    from agent.config import config_from_raw

    with pytest.raises(ValueError, match="backends.cloud") as e:
        config_from_raw({"backends": {"cloud": {"kind": "openai", "model": "m", "base_url": ADDRESS, "auth": "siwc"}}})
    assert "api_mode" in clean(e.value)
