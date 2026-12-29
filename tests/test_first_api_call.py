from __future__ import annotations

import json
import os
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import keystore, retries
from agent.config import BackendConfig, load_config
from agent.control.server import create_app
from agent.cost import BudgetStop
from agent.models import tiers
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError, Retryable, child_env
from test_live_credentials import ROOT, anthropic_api, fake_server  # noqa: F401  (a fixture)

NAME, OTHER = "ANTHROPIC_API_KEY", "SECOND_CLAUDE_KEY"
SAVED, IN_ENV = "invented-saved-0123456789", "invented-environment-0123456789"
PINNED = "claude-opus-5"


@pytest.fixture(autouse=True)
def _alone(monkeypatch, tmp_path):
    for k in [k for k in os.environ if k.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(retries, "wait_s", lambda n, after: 0.0)
    tiers.forget()
    yield
    tiers.forget()


def _error(status, kind, text):
    return status, "application/json", json.dumps({"type": "error", "error": {"type": kind, "message": text}}).encode()


def _says(e):
    return lambda path, body: e


@pytest.fixture
def service(fake_server, monkeypatch):  # noqa: F811
    def start(respond=anthropic_api):
        srv, base = fake_server(respond)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
        srv.keys = []
        real = srv.RequestHandlerClass.do_POST

        class Noting(srv.RequestHandlerClass):
            def do_POST(self):
                srv.keys.append(self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer "))
                real(self)

        srv.RequestHandlerClass = Noting
        return srv
    return start


def _backend(**cfg):
    return AnthropicBackend("cloud", BackendConfig(**{"kind": "anthropic", "model": PINNED, **cfg}))


# ---- R7: which key a call is made with

@pytest.mark.parametrize("older", [False, True])
def test_the_shipped_config_offers_the_anthropic_key_on_the_keys_page(tmp_path, older):
    lines = (ROOT / "config.yaml").read_text(encoding="utf-8").splitlines()
    kept = [x for x in lines if not (older and "api_key_env" in x)]
    (tmp_path / "config.yaml").write_text("\n".join(kept), encoding="utf-8")
    named = keystore.declared(load_config(tmp_path / "config.yaml"))
    assert "cloud" in named[NAME] and "review" in named[NAME]


def test_a_key_saved_on_the_keys_page_makes_the_call(service):
    srv = service()
    keystore.put(NAME, SAVED)
    assert _backend().complete("p", "t").text == "pong"
    assert srv.keys == [SAVED]


def test_a_running_console_uses_a_saved_and_a_removed_key_at_once(service):
    srv, b = service(), _backend()
    with pytest.raises(BackendError, match="Keys page"):
        b.complete("p", "t")
    keystore.put(NAME, SAVED)
    b.complete("p", "t")
    keystore.put(NAME, SAVED + "-second")
    b.complete("p", "t")
    keystore.remove(NAME)
    with pytest.raises(BackendError, match="Keys page"):
        b.complete("p", "t")
    assert srv.keys == [SAVED, SAVED + "-second"]


@pytest.mark.parametrize("var", [NAME, "ANTHROPIC_AUTH_TOKEN"])
def test_the_environment_wins_over_a_saved_key(service, monkeypatch, var):
    srv = service()
    keystore.put(NAME, SAVED)
    monkeypatch.setenv(var, IN_ENV)
    _backend().complete("p", "t")
    assert srv.keys == [IN_ENV]


def test_a_sign_in_profile_wins_over_a_saved_key(service, monkeypatch, tmp_path):
    srv, home = service(), tmp_path / "anthropic"
    (home / "configs").mkdir(parents=True)
    (home / "credentials").mkdir()
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(home))
    keystore.put(NAME, SAVED)
    b = _backend()
    import anthropic

    class WithProfile(anthropic.Anthropic):
        def __init__(self, **kw):
            signed_in = {} if "api_key" in kw else {"credentials": lambda **_: anthropic.lib.credentials.AccessToken(IN_ENV)}
            super().__init__(**kw, **signed_in)

    monkeypatch.setattr(anthropic, "Anthropic", WithProfile)
    b.complete("p", "t")
    assert srv.keys == [IN_ENV]


def test_a_key_that_the_backend_names_itself_is_the_one_it_uses(service, monkeypatch):
    srv = service()
    monkeypatch.setenv(NAME, IN_ENV)
    keystore.put(OTHER, SAVED)
    _backend(api_key_env=OTHER).complete("p", "t")
    assert srv.keys == [SAVED]


def test_a_saved_key_never_goes_to_the_users_own_model_server(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:11434")
    keystore.put(NAME, SAVED)
    with pytest.raises(BackendError, match="user's own"):
        _backend().complete("p", "t")


def test_a_saved_key_never_reaches_a_program_that_the_agent_starts(service):
    service()
    keystore.put(NAME, SAVED)
    _backend().complete("p", "t")
    for env in (dict(os.environ), child_env("test"), keystore.scrubbed(dict(os.environ))):
        assert SAVED not in env.values()


# ---- R2: what the owner is told

REFUSED = {
    "wrong key": (_error(401, "authentication_error", "invalid x-api-key"), ["invalid x-api-key", "Keys page"]),
    "no credit": (_error(400, "invalid_request_error", "Your credit balance is too low to access the API."), ["credit balance is too low", "Billing"]),
    "not allowed": (_error(403, "permission_error", "not for this key"), ["not for this key", "another key"]),
}


@pytest.fixture
def console(ctx, workspace):
    ctx.config.limits.max_retries = 1

    def use(model="opus"):
        cfg = BackendConfig(kind="anthropic", model=model)
        ctx.config.backends["cloud"], ctx.backends["cloud"] = cfg, AnthropicBackend("cloud", cfg)
        app = create_app(ctx)
        return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False,
                          headers={"Authorization": "Bearer " + app.state.token})
    return use


def _asked(api):
    cid = api.post("/conversations", json={}).json()["id"]
    return cid, api.post(f"/conversations/{cid}/messages", json={"text": "hi"}).json()["task_id"]


def _shown(api, cid, tid):
    alone, [item] = api.get(f"/tasks/{tid}").json(), api.get(f"/conversations/{cid}").json()["items"]
    assert (alone["why"], alone["status"]) == (item["why"], item["status"])
    return item["status"], item["why"]


@pytest.mark.parametrize("model", ["opus", PINNED])
@pytest.mark.parametrize("case", REFUSED)
def test_a_refused_plan_says_why_and_what_to_do(console, service, case, model):
    answer, words = REFUSED[case]
    service(_says(answer))
    keystore.put(NAME, SAVED)
    api = console(model)
    cid, tid = _asked(api)
    r = api.post(f"/tasks/{tid}/plan")
    status, why = _shown(api, cid, tid)
    assert r.status_code == 502 and status == "pending"
    for text in (r.json()["detail"], why):
        assert all(w in text for w in words), text
        assert SAVED not in r.text and "BackendError" not in text


def test_the_wrong_key_is_told_with_the_place_it_came_from(service, monkeypatch):
    service(_says(REFUSED["wrong key"][0]))
    keystore.put(NAME, SAVED)
    with pytest.raises(BackendError, match="from the Keys page"):
        _backend().complete("p", "t")
    monkeypatch.setenv(NAME, IN_ENV)
    with pytest.raises(BackendError, match=f"from {NAME} in the environment"):
        _backend().complete("p", "t")


def test_no_key_at_all_says_where_to_put_one(console, service):
    srv, api = service(), console()
    cid, tid = _asked(api)
    detail = api.post(f"/tasks/{tid}/plan").json()["detail"]
    assert "Keys page" in detail and NAME in detail and _shown(api, cid, tid) == ("pending", detail)
    assert srv.requests == []


@pytest.mark.parametrize("model", ["opus", PINNED])
def test_a_service_that_cannot_be_reached_is_tried_again_and_then_told(console, service, monkeypatch, model):
    def hang_up(path, body):
        raise ConnectionAbortedError
    srv = service(hang_up)
    monkeypatch.setattr(srv, "handle_error", lambda *a: None)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", os.environ["ANTHROPIC_BASE_URL"] + "/?token=hidden-part-of-the-address")
    keystore.put(NAME, SAVED)
    api = console(model)
    cid, tid = _asked(api)
    r = api.post(f"/tasks/{tid}/plan")
    status, why = _shown(api, cid, tid)
    assert r.status_code == 502 and status == "pending" and why == r.json()["detail"]
    assert "could not be reached" in why and "internet connection" in why and "hidden-part" not in r.text
    assert len(api.get(f"/tasks/{tid}").json()["retries"]) == 2


def test_a_plan_that_comes_after_all_takes_the_reason_away(console, service):
    answers = {"now": _error(401, "authentication_error", "invalid x-api-key")}
    service(lambda path, body: answers.get("now") or anthropic_api(path, body))
    keystore.put(NAME, SAVED)
    api = console(PINNED)
    cid, tid = _asked(api)
    api.post(f"/tasks/{tid}/plan")
    assert _shown(api, cid, tid)[1]
    answers.clear()
    assert api.post(f"/tasks/{tid}/plan").status_code == 200
    assert _shown(api, cid, tid) == ("pending", "")


def test_a_plan_without_budget_leaves_its_reason(console, ctx, monkeypatch):
    api = console(PINNED)
    cid, tid = _asked(api)

    def broke(*a, **k):
        raise BudgetStop("the budget of $0.10 is used up")
    monkeypatch.setattr(ctx, "call_model", broke)
    assert api.post(f"/tasks/{tid}/plan").status_code == 409
    assert _shown(api, cid, tid) == ("pending", "the budget of $0.10 is used up")


@pytest.mark.parametrize("background", ["true", "false"])
def test_a_run_that_the_service_refuses_says_why(console, service, background):
    from agent.control.server.shared import _runs

    service(_says(REFUSED["wrong key"][0]))
    keystore.put(NAME, SAVED)
    api = console(PINNED)
    cid, tid = _asked(api)
    api.post(f"/tasks/{tid}/run?background={background}")
    if background == "true":
        _runs[tid].join(60)
    status, why = _shown(api, cid, tid)
    assert status == "failed" and "invalid x-api-key" in why and "Keys page" in why and SAVED not in why


def test_other_errors_stay_hidden(console, ctx, monkeypatch):
    api = console(PINNED)
    cid, tid = _asked(api)

    def broken(*a, **k):
        raise RuntimeError("an inner detail")
    monkeypatch.setattr(ctx, "call_model", broken)
    r = api.post(f"/tasks/{tid}/plan")
    assert r.status_code == 500 and "inner detail" not in r.text
    api.post(f"/tasks/{tid}/run?background=false")
    assert _shown(api, cid, tid) == ("failed", "crashed")


def test_a_lost_connection_is_still_tried_again_when_the_model_name_is_looked_up():
    import anthropic

    lost = anthropic.APIConnectionError(request=httpx.Request("GET", "https://api.anthropic.com"))

    def listing():
        raise lost
    b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="opus"), client=NS(models=NS(list=listing)))
    with pytest.raises(Retryable):
        b.complete("p", "t")


@pytest.mark.parametrize("var", [NAME, "ANTHROPIC_AUTH_TOKEN"])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_key_in_the_environment_does_not_hide_the_saved_one(service, monkeypatch, var, blank):
    srv = service()
    monkeypatch.setenv(var, blank)
    keystore.put(NAME, SAVED)
    _backend().complete("p", "t")
    assert srv.keys == [SAVED]


@pytest.mark.parametrize("real", [NAME, "ANTHROPIC_AUTH_TOKEN"])
def test_a_blank_variable_does_not_hide_the_other_one(service, monkeypatch, real):
    srv = service()
    monkeypatch.setenv(NAME, "  ")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "  ")
    monkeypatch.setenv(real, IN_ENV)
    keystore.put(NAME, SAVED)
    _backend().complete("p", "t")
    assert srv.keys == [IN_ENV]


@pytest.mark.parametrize("var", [NAME, "ANTHROPIC_AUTH_TOKEN"])
def test_only_a_blank_key_is_no_key(service, monkeypatch, var):
    srv = service()
    monkeypatch.setenv(var, "  ")
    with pytest.raises(BackendError, match="Keys page"):
        _backend().complete("p", "t")
    assert srv.keys == [] and keystore.source(var) is None
