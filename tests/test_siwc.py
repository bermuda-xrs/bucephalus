from __future__ import annotations

import base64
import hashlib
import json
import logging
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent import keystore, siwc  # noqa: E402
from agent.config import BackendConfig  # noqa: E402
from agent.models.base import BackendError, NotLoggedIn  # noqa: E402

ACCESS = "eyJ.access-" + "a" * 900
REFRESH = "rt-" + "r" * 300
ACCESS2 = "eyJ.access2-" + "b" * 900
REFRESH2 = "rt2-" + "s" * 300


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.posts: list[tuple[str, dict]] = []

    def post(self, url, data=None, **kw):
        self.posts.append((url, dict(data or {})))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def tokens(access=ACCESS, refresh=REFRESH, expires_in=3600, scope=siwc.SCOPE):
    return Resp(200, {"access_token": access, "refresh_token": refresh, "id_token": "idt",
                      "token_type": "Bearer", "expires_in": expires_in, "scope": scope})


def stored(expires_at):
    keystore.put(siwc.CLIENT_KEY, "oaiapp_123")
    keystore.put(siwc.ACCESS_KEY, ACCESS, limit=siwc.TOKEN_LEN)
    keystore.put(siwc.REFRESH_KEY, REFRESH, limit=siwc.TOKEN_LEN)
    keystore.put(siwc.EXPIRES_KEY, str(int(expires_at)))


def test_pkce_challenge_is_s256_of_the_verifier():
    v, c = siwc.pkce()
    assert 43 <= len(v) <= 128
    assert c == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    assert siwc.pkce()[0] != v


def test_authorize_url_carries_the_documented_parameters():
    u = siwc.authorize_url("dynamic_agent_client", "http://127.0.0.1:5555/auth/callback", "st", "nn", "ch",
                           "urn:uuid:host", new=True)
    parts = urlsplit(u)
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://auth.openai.com/api/accounts/authorize"
    assert q["client_id"] == "dynamic_agent_client" and q["response_type"] == "code"
    assert "chatgpt.tokens.use.direct" in q["scope"].split() and "offline_access" in q["scope"].split()
    assert q["resource"] == "https://api.openai.com/v1"
    assert q["code_challenge_method"] == "S256" and q["code_challenge"] == "ch"
    assert q["state"] == "st" and q["nonce"] == "nn" and q["ext_agent_host_id"] == "urn:uuid:host"
    assert q["redirect_uri"] == "http://127.0.0.1:5555/auth/callback" and "agent_name_hint" in q
    again = parse_qs(urlsplit(siwc.authorize_url("oaiapp_1", "r", "s", "n", "c", "h", new=False)).query)
    assert "agent_name_hint" not in again


def test_state_mismatch_is_refused():
    with pytest.raises(siwc.SiwcError, match="state"):
        siwc.parse_callback("127.0.0.1", "/auth/callback?code=c&state=evil", "good")
    assert siwc.parse_callback("127.0.0.1", "/auth/callback?code=c&state=good&client_id=oaiapp_9", "good") == {
        "code": "c", "state": "good", "client_id": "oaiapp_9"}


def test_callback_refuses_non_loopback_and_wrong_path_and_denial():
    for peer in ("192.168.1.5", "10.0.0.1", "::ffff:8.8.8.8", "0.0.0.0"):
        with pytest.raises(siwc.SiwcError, match="loopback"):
            siwc.parse_callback(peer, "/auth/callback?code=c&state=s", "s")
    with pytest.raises(siwc.SiwcError, match="path"):
        siwc.parse_callback("127.0.0.1", "/callback?code=c&state=s", "s")
    with pytest.raises(siwc.SiwcError, match="access_denied"):
        siwc.parse_callback("127.0.0.1", "/auth/callback?error=access_denied&state=s", "s")


def test_listener_binds_loopback_on_an_ephemeral_port():
    with siwc.Listener("s") as ln:
        host, port = ln.server.server_address[:2]
        assert host == "127.0.0.1" and port not in (0, 1455)
        assert ln.redirect_uri == f"http://127.0.0.1:{port}/auth/callback"
        t = threading.Thread(target=lambda: urllib.request.urlopen(ln.redirect_uri + "?code=c&state=s").read())
        t.start()
        assert ln.wait(5)["code"] == "c"
        t.join()


def drive_login(http, callback_extra="&client_id=oaiapp_new", state_override=None, seen=None):
    if seen is None:
        seen = {}

    def browser(url):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        seen.update(q)
        state = state_override or q["state"]
        target = f"{q['redirect_uri']}?code=thecode&state={state}{callback_extra}"
        if state_override is not None:
            try:
                urllib.request.urlopen(target, timeout=5).read()
            except urllib.error.HTTPError as e:
                seen["error_page"] = e.code
                seen["error_body"] = e.read()
            return
        threading.Thread(target=lambda: urllib.request.urlopen(target).read()).start()

    siwc.login(open_browser=browser, http=http, timeout=5)
    return seen


def test_login_registers_saves_client_before_exchange_and_stores_tokens(caplog):
    caplog.set_level(logging.DEBUG)
    http = FakeHttp(tokens())
    seen = drive_login(http)
    assert seen["client_id"] == "dynamic_agent_client"
    url, form = http.posts[0]
    assert url == "https://auth.openai.com/api/accounts/oauth/token"
    assert form["grant_type"] == "authorization_code" and form["client_id"] == "oaiapp_new"
    assert form["code"] == "thecode" and form["redirect_uri"] == seen["redirect_uri"]
    assert form["resource"] == "https://api.openai.com/v1"
    v = form["code_verifier"]
    assert base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode() == seen["code_challenge"]
    assert keystore.get(siwc.ACCESS_KEY) == ACCESS and keystore.get(siwc.REFRESH_KEY) == REFRESH
    assert keystore.get(siwc.CLIENT_KEY) == "oaiapp_new"
    assert keystore.get(siwc.HOST_KEY) == seen["ext_agent_host_id"]
    assert 3500 < int(keystore.get(siwc.EXPIRES_KEY)) - time.time() <= 3600
    assert ACCESS not in caplog.text and REFRESH not in caplog.text


def test_failed_exchange_keeps_the_issued_client_id():
    with pytest.raises(siwc.SiwcError):
        drive_login(FakeHttp(Resp(400, {"error": "invalid_grant"})))
    assert keystore.get(siwc.CLIENT_KEY) == "oaiapp_new" and keystore.get(siwc.ACCESS_KEY) is None


def test_reauth_reuses_the_issued_client_and_refuses_another():
    keystore.put(siwc.CLIENT_KEY, "oaiapp_old")
    seen = drive_login(FakeHttp(tokens()), callback_extra="")
    assert seen["client_id"] == "oaiapp_old" and "agent_name_hint" not in seen
    with pytest.raises(siwc.SiwcError, match="client"):
        drive_login(FakeHttp(tokens()), callback_extra="&client_id=oaiapp_other")


def test_login_without_plan_scope_stores_nothing():
    with pytest.raises(siwc.SiwcError, match="chatgpt.tokens.use.direct"):
        drive_login(FakeHttp(tokens(scope="openid profile email")))
    assert keystore.get(siwc.ACCESS_KEY) is None


def test_login_state_mismatch_exchanges_nothing():
    http = FakeHttp(tokens())
    seen = {}
    with pytest.raises(siwc.SiwcError):
        drive_login(http, state_override="forged", seen=seen)
    assert http.posts == []
    assert seen["error_page"] == 400 and seen["error_body"]


def test_fresh_token_is_used_without_refresh():
    stored(time.time() + 3000)
    http = FakeHttp()
    assert siwc.bearer(http=http) == ACCESS and http.posts == []


def test_refresh_happens_before_expiry_and_rotates(caplog):
    caplog.set_level(logging.DEBUG)
    stored(time.time() + siwc.SKEW_S - 10)
    http = FakeHttp(tokens(ACCESS2, REFRESH2))
    assert siwc.bearer(http=http) == ACCESS2
    url, form = http.posts[0]
    assert url == siwc.TOKEN_URL
    assert form == {"grant_type": "refresh_token", "client_id": "oaiapp_123", "refresh_token": REFRESH,
                    "resource": "https://api.openai.com/v1"}
    assert keystore.get(siwc.REFRESH_KEY) == REFRESH2
    assert ACCESS2 not in caplog.text and REFRESH not in caplog.text and REFRESH2 not in caplog.text


@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_expired", "refresh_token_reused"])
def test_failed_refresh_is_not_logged_in_and_clears_tokens(code):
    stored(time.time() - 1)
    with pytest.raises(NotLoggedIn) as e:
        siwc.bearer(http=FakeHttp(Resp(400, {"error": code})))
    assert REFRESH not in str(e.value) and "bucephalus login chatgpt" in str(e.value)
    assert keystore.get(siwc.ACCESS_KEY) is None and keystore.get(siwc.REFRESH_KEY) is None
    assert keystore.get(siwc.CLIENT_KEY) == "oaiapp_123"


def test_transient_refresh_failure_keeps_tokens():
    stored(time.time() - 1)
    with pytest.raises(BackendError) as e:
        siwc.bearer(http=FakeHttp(Resp(503, {"detail": "busy"})))
    assert not isinstance(e.value, NotLoggedIn)
    assert keystore.get(siwc.REFRESH_KEY) == REFRESH


def test_no_tokens_is_not_logged_in():
    with pytest.raises(NotLoggedIn):
        siwc.bearer(http=FakeHttp())
    assert siwc.status() == {"logged_in": False, "plan": None}
    stored(time.time() + 3000)
    assert siwc.status()["logged_in"] is True


def test_logout_revokes_and_removes_tokens_but_keeps_registration():
    stored(time.time() + 3000)
    http = FakeHttp(Resp(200, {}))
    assert siwc.logout(http=http) is True
    url, form = http.posts[0]
    assert url == "https://auth.openai.com/api/accounts/oauth/revoke"
    assert form == {"token": REFRESH, "token_type_hint": "refresh_token", "client_id": "oaiapp_123"}
    assert keystore.get(siwc.ACCESS_KEY) is None and keystore.get(siwc.REFRESH_KEY) is None
    assert keystore.get(siwc.CLIENT_KEY) == "oaiapp_123"
    stored(time.time() + 3000)
    assert siwc.logout(http=FakeHttp(OSError("offline"))) is False
    assert keystore.get(siwc.REFRESH_KEY) is None


def test_console_key_limit_unchanged():
    with pytest.raises(ValueError):
        keystore.put("X", "a" * (keystore.MAX_LEN + 1))


def test_siwc_backend_bills_as_plan_and_needs_no_key():
    c = BackendConfig(kind="openai", model="gpt-6.2-sol", auth="siwc", api_mode="responses")
    assert c.billing == "plan" and c.resolved_base_url == "https://api.openai.com/v1"
    assert BackendConfig(kind="openai", model="m", base_url="http://x/v1").billing == "api"
    with pytest.raises(ValueError):
        BackendConfig(kind="openai", model="m", auth="siwc", api_key_env="OPENAI_API_KEY", api_mode="responses")
    with pytest.raises(ValueError):
        BackendConfig(kind="openai", model="m", auth="siwc")


def test_status_and_login_commands(monkeypatch):
    from types import SimpleNamespace as NS

    from rich.console import Console

    from agent import cli
    from agent.models.registry import build_backend

    monkeypatch.setattr(cli, "load_theme", lambda ctx: {"warning": "yellow"})
    b = build_backend("gpt", BackendConfig(kind="openai", model="m", auth="siwc", api_mode="responses"))
    keyed = build_backend("api", BackendConfig(kind="openai", model="m", base_url="http://x/v1"))
    ctx = NS(conn=NS(execute=lambda *a: NS(fetchall=list)), pending_approvals=list, backends={"gpt": b, "api": keyed})
    con = Console(record=True, width=200)
    cli.cmd_status(ctx, None, con)
    out = con.export_text()
    assert "gpt: not signed in to ChatGPT - run `bucephalus login chatgpt`" in out and "api:" not in out
    stored(time.time() + 3000)
    cli.cmd_status(ctx, None, con)
    assert "gpt: signed in to ChatGPT" in con.export_text()

    calls = []
    monkeypatch.setattr(siwc, "login", lambda **kw: calls.append("in"))
    monkeypatch.setattr(siwc, "logout", lambda: calls.append("out") or True)
    args = cli.build_parser().parse_args(["login", "chatgpt"])
    assert args.fn(ctx, args, con) == 0
    args = cli.build_parser().parse_args(["logout", "chatgpt"])
    assert args.fn(ctx, args, con) == 0
    assert calls == ["in", "out"]
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["login", "claude"])


class Calls(FakeHttp):
    def __init__(self, during, *responses):
        super().__init__(*responses)
        self.during = during

    def post(self, url, data=None, **kw):
        r = super().post(url, data, **kw)
        during, self.during = self.during, None
        if during:
            during()
        return r


@pytest.mark.parametrize("write", [1, 2, 3])
def test_a_crash_while_the_new_sign_in_is_saved_leaves_a_whole_one(monkeypatch, write):
    stored(time.time() - 1)
    real, n = keystore._write, []

    def crash(p, d):
        if d.get(siwc.ACCESS_KEY) == ACCESS2 or d.get(siwc.REFRESH_KEY) == REFRESH2:
            n.append(1)
            if len(n) == write:
                raise KeyboardInterrupt
        real(p, d)

    monkeypatch.setattr(keystore, "_write", crash)
    try:
        siwc.bearer(http=FakeHttp(tokens(ACCESS2, REFRESH2)))
    except KeyboardInterrupt:
        pass
    kept = (keystore.get(siwc.ACCESS_KEY), keystore.get(siwc.REFRESH_KEY), int(keystore.get(siwc.EXPIRES_KEY)) > time.time())
    assert kept in ((ACCESS, REFRESH, False), (ACCESS2, REFRESH2, True))


def test_nothing_is_asked_when_the_answer_could_not_be_saved(monkeypatch):
    stored(time.time() - 1)
    monkeypatch.setattr(keystore, "_write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    http = FakeHttp(tokens(ACCESS2, REFRESH2))
    with pytest.raises(BackendError, match="kept"):
        siwc.bearer(http=http)
    assert http.posts == [], "the server would have replaced the old sign-in"


def test_a_refresh_that_ends_after_sign_out_does_not_bring_the_sign_in_back():
    stored(time.time() - 1)
    out = FakeHttp(Resp(200, {}))
    http = Calls(lambda: siwc.logout(http=out), tokens(ACCESS2, REFRESH2), Resp(200, {}))
    with pytest.raises(NotLoggedIn):
        siwc.bearer(http=http)
    assert siwc.status()["logged_in"] is False and keystore.get(siwc.ACCESS_KEY) is None
    assert out.posts[0][1]["token"] == REFRESH
    assert http.posts[1] == (siwc.REVOKE_URL, {"token": REFRESH2, "token_type_hint": "refresh_token", "client_id": "oaiapp_123"})


def test_a_refused_refresh_does_not_remove_a_newer_sign_in():
    stored(time.time() - 1)

    def sign_in_again():
        stored(time.time() + 3000)
        keystore.put(siwc.REFRESH_KEY, REFRESH2, limit=siwc.TOKEN_LEN)

    http = Calls(sign_in_again, Resp(400, {"error": "refresh_token_reused"}))
    assert siwc.bearer(http=http) == ACCESS
    assert keystore.get(siwc.REFRESH_KEY) == REFRESH2


def test_two_programs_refresh_one_after_the_other(monkeypatch):
    stored(time.time() - 1)
    inside, go, got = threading.Event(), threading.Event(), []
    first = Calls(lambda: (inside.set(), go.wait(20)), tokens(ACCESS2, REFRESH2))
    second = FakeHttp(tokens("never", "never"))

    def refresh(http, lock):
        monkeypatch.setattr(siwc, "_lock", lock)
        got.append(siwc.bearer(http=http))

    a = threading.Thread(target=refresh, args=(first, threading.Lock()))
    a.start()
    assert inside.wait(20)
    b = threading.Thread(target=refresh, args=(second, threading.Lock()))  # another program has a lock of its own
    b.start()
    b.join(0.5)
    go.set()
    a.join(20)
    b.join(20)
    assert got == [ACCESS2, ACCESS2] and second.posts == []


@pytest.mark.parametrize("status", [408, 429])
def test_a_server_that_asks_us_to_wait_does_not_end_the_sign_in(status):
    stored(time.time() - 1)
    with pytest.raises(BackendError):
        siwc.bearer(http=FakeHttp(Resp(status, {})))
    assert keystore.get(siwc.REFRESH_KEY) == REFRESH


@pytest.mark.parametrize("body, refresh", [({"access_token": ACCESS2}, REFRESH), ({"refresh_token": REFRESH2}, None), (["odd"], None)])
def test_a_refresh_answer_with_parts_missing(body, refresh):
    stored(time.time() - 1)
    if refresh:
        assert siwc.bearer(http=FakeHttp(Resp(200, body))) == ACCESS2
    else:
        with pytest.raises(BackendError):
            siwc.bearer(http=FakeHttp(Resp(200, body)))
    assert keystore.get(siwc.REFRESH_KEY) == REFRESH


def _answer(ln, query):
    try:
        with urllib.request.urlopen(f"{ln.redirect_uri}?{query}", timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


def test_a_program_that_holds_the_sign_in_page_open_does_not_block_it():
    with siwc.Listener("s") as ln:
        host, port = ln.server.server_address[:2]
        with socket.create_connection((host, port)), socket.create_connection((host, port)) as half:
            half.sendall(b"GET /auth/callback?code=x")
            time.sleep(0.3)
            assert _answer(ln, "code=c&state=s")[0] == 200
            assert ln.wait(5)["code"] == "c"


@pytest.mark.parametrize("query", ["error=access_denied", "error=access_denied&state=other", "code=x&state=%C3%A9", ""])
def test_a_cancel_from_another_program_does_not_end_the_sign_in(query):
    with siwc.Listener("s") as ln:
        assert _answer(ln, query)[0] == 400
        assert not ln.done.is_set()
        assert "Signed in" in _answer(ln, "code=c&state=s")[1]
        time.sleep(0.3)
        assert _answer(ln, "error=late&state=s")[0] == 400
        assert ln.wait(5)["code"] == "c"


def test_a_sign_in_that_times_out_says_that_foreign_answers_were_refused():
    with siwc.Listener("s") as ln:
        _answer(ln, "code=x&state=other")
        with pytest.raises(siwc.SiwcError, match="in time.*did not belong"):
            ln.wait(0.1)


def test_the_reason_of_a_stopped_sign_in_holds_no_control_characters():
    with pytest.raises(siwc.SiwcError) as e:
        siwc.parse_callback("127.0.0.1", "/auth/callback?error=no%1b%5B2J%0Away&state=s", "s")
    assert str(e.value).isprintable()


def test_another_program_cannot_take_over_the_port_of_the_sign_in_page():
    with siwc.Listener("s") as ln, socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            other.bind(ln.server.server_address[:2])
            other.listen()
