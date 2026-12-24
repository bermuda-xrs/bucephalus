from __future__ import annotations

import base64
import hashlib
import ipaddress
import secrets
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from . import keystore
from .models.base import BackendError, NotLoggedIn
from .runlock import RunLock, RunLockBusy

AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
REVOKE_URL = "https://auth.openai.com/api/accounts/oauth/revoke"
RESOURCE = "https://api.openai.com/v1"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
REGISTER = "dynamic_agent_client"
APP_NAME = "Bucephalus"
CALLBACK_PATH = "/auth/callback"
USAGE_URL = "https://chatgpt.com/settings/usage"
ACCESS_KEY, REFRESH_KEY, EXPIRES_KEY = "SIWC_ACCESS_TOKEN", "SIWC_REFRESH_TOKEN", "SIWC_EXPIRES_AT"
TOKENS = (ACCESS_KEY, REFRESH_KEY, EXPIRES_KEY)
CLIENT_KEY, HOST_KEY = "SIWC_CLIENT_ID", "SIWC_HOST_ID"
TOKEN_LEN = 16384
SKEW_S = 300
LOGIN = "not signed in to ChatGPT: run `bucephalus login chatgpt`, then try again"
REFRESH_WAIT_S = 90
_lock = threading.Lock()


class SiwcError(RuntimeError):
    pass


class NotThisSignIn(SiwcError):
    pass


def pkce() -> tuple[str, str]:
    v = secrets.token_urlsafe(64)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def authorize_url(client_id: str, redirect_uri: str, state: str, nonce: str, challenge: str, host_id: str,
                  new: bool) -> str:
    q = {"client_id": client_id, **({"agent_name_hint": APP_NAME} if new else {}), "ext_agent_host_id": host_id,
         "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPE, "resource": RESOURCE,
         "state": state, "nonce": nonce, "code_challenge_method": "S256", "code_challenge": challenge}
    return f"{AUTHORIZE_URL}?{urlencode(q)}"


def _loopback(peer: str) -> bool:
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def parse_callback(peer: str, target: str, state: str) -> dict:
    if not _loopback(peer):
        raise SiwcError(f"callback from {peer} refused: only loopback may answer")
    parts = urlsplit(target)
    if parts.path != CALLBACK_PATH:
        raise SiwcError(f"callback path {parts.path!r} is not {CALLBACK_PATH}")
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    if not secrets.compare_digest(q.get("state", "").encode(), state.encode()):
        raise NotThisSignIn("callback state does not match this sign-in; refused")
    if "error" in q:
        raise SiwcError(f"sign-in stopped: {''.join(c if c.isprintable() else ' ' for c in q['error'])[:200]}")
    if not q.get("code"):
        raise SiwcError("callback carried no code")
    return {k: q[k] for k in ("code", "state", "client_id") if k in q}


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows it lets another program listen on the same port


class Listener:
    def __init__(self, state: str):
        self.state, self.result, self.error, self.refused = state, None, None, 0
        self.done, self.closed, self.answering = threading.Event(), threading.Event(), threading.Lock()
        me = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self):
                peer = self.client_address[0]
                if not _loopback(peer) or urlsplit(self.path).path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                with me.answering:
                    try:
                        if me.result or me.error:
                            raise NotThisSignIn("this sign-in was already answered")
                        me.result = parse_callback(peer, self.path, me.state)
                        msg = "Signed in to ChatGPT. You can close this tab."
                    except NotThisSignIn:
                        me.refused, msg = me.refused + 1, None
                    except SiwcError as e:
                        me.error, msg = e, "Sign-in failed. Return to Bucephalus."
                if msg is None:
                    self.send_error(400)
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(msg.encode())
                finally:
                    me.done.set()

            def log_message(self, *a):
                pass

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.server.timeout = 0.2
        self.redirect_uri = f"http://127.0.0.1:{self.server.server_address[1]}{CALLBACK_PATH}"

    def __enter__(self):
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()
        return self

    def _serve(self):
        while not self.closed.is_set():
            self.server.handle_request()

    def wait(self, timeout: float) -> dict:
        if not self.done.wait(timeout):
            foreign = f" ({self.refused} that did not belong to this sign-in refused)" if self.refused else ""
            raise SiwcError(f"no answer from the browser in time; sign-in abandoned{foreign}")
        if self.error:
            raise self.error
        return self.result

    def __exit__(self, *a):
        self.closed.set()
        self.done.set()
        self._t.join(2)
        self.server.server_close()


def _http(http):
    if http is not None:
        return http
    import httpx

    return httpx


def _code(r) -> str:
    try:
        e = r.json().get("error")
    except Exception:  # noqa: BLE001
        return ""
    return str((e.get("code") or e.get("type")) if isinstance(e, dict) else e or "")


def _tokens(tok: dict, refresh: str = "") -> dict[str, str]:
    return {ACCESS_KEY: str(tok["access_token"]), REFRESH_KEY: str(tok.get("refresh_token") or refresh),
            EXPIRES_KEY: str(int(time.time() + int(tok.get("expires_in") or 3600)))}


def _revoke(http, refresh: str, client: str) -> bool:
    try:
        return _http(http).post(REVOKE_URL, data={"token": refresh, "token_type_hint": "refresh_token",
                                                  "client_id": client}, timeout=30).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def login(open_browser=webbrowser.open, http=None, timeout: float = 300, show=None) -> None:
    host = keystore.get(HOST_KEY)
    if not host:
        host = f"urn:uuid:{uuid.uuid4()}"
        keystore.put(HOST_KEY, host)
    saved = keystore.get(CLIENT_KEY)
    verifier, challenge = pkce()
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with Listener(state) as ln:
        url = authorize_url(saved or REGISTER, ln.redirect_uri, state, nonce, challenge, host, new=not saved)
        if show:
            show(url)
        open_browser(url)
        cb = ln.wait(timeout)
    issued = cb.get("client_id")
    if saved and issued and issued != saved:
        raise SiwcError("the callback named a different client than this sign-in used; refused")
    client = saved or issued
    if not client:
        raise SiwcError("registration incomplete: the callback carried no client_id")
    if not saved:
        keystore.put(CLIENT_KEY, client)
    r = _http(http).post(TOKEN_URL, data={"grant_type": "authorization_code", "client_id": client,
                                          "code": cb["code"], "code_verifier": verifier,
                                          "redirect_uri": ln.redirect_uri, "resource": RESOURCE}, timeout=30)
    if r.status_code != 200:
        raise SiwcError(f"code exchange failed: HTTP {r.status_code} {_code(r)}".rstrip())
    tok = r.json()
    if PLAN_SCOPE not in str(tok.get("scope", "")).split():
        raise SiwcError(f"ChatGPT plan usage was not granted ({PLAN_SCOPE} missing); nothing stored")
    try:
        keystore.put_all(_tokens(tok), TOKEN_LEN)
    except (KeyError, ValueError):
        raise SiwcError("ChatGPT's answer held no complete sign-in; nothing stored") from None


def _saved() -> tuple[str | None, str]:
    access, refresh = keystore.get(ACCESS_KEY), keystore.get(REFRESH_KEY)
    if not refresh or not access:
        raise NotLoggedIn(LOGIN)
    return access if int(keystore.get(EXPIRES_KEY) or 0) - time.time() > SKEW_S else None, refresh


def bearer(http=None) -> str:
    access, _ = _saved()
    if access:
        return access
    with _lock:
        try:
            with RunLock(keystore.path().with_name(".siwc.lock"), label="ChatGPT sign-in", wait_s=REFRESH_WAIT_S):
                return _refresh(http)
        except RunLockBusy:
            raise BackendError("another program is renewing the ChatGPT sign-in; try again") from None


def _refresh(http) -> str:
    access, refresh = _saved()
    if access:
        return access
    client, mine = keystore.get(CLIENT_KEY) or "", (REFRESH_KEY, refresh)
    try:
        keystore.put_all({})  # the server replaces the old sign-in when it answers, so the file has to take the new one
    except (keystore.Refused, OSError) as e:
        raise BackendError(f"ChatGPT token refresh not started, its answer could not be saved: {e}; tokens kept") from None
    try:
        r = _http(http).post(TOKEN_URL, data={"grant_type": "refresh_token", "client_id": client,
                                              "refresh_token": refresh, "resource": RESOURCE}, timeout=30)
    except Exception as e:  # noqa: BLE001
        raise BackendError(f"ChatGPT token refresh failed ({type(e).__name__}); tokens kept") from None
    if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
        if keystore.take(*TOKENS, only_if=mine):
            raise NotLoggedIn(f"ChatGPT sign-in expired ({_code(r) or r.status_code}): "
                              "run `bucephalus login chatgpt`, then try again")
    elif r.status_code != 200:
        raise BackendError(f"ChatGPT token refresh failed: HTTP {r.status_code}; tokens kept")
    else:
        try:
            new = _tokens(r.json(), refresh)
            if keystore.put_all(new, TOKEN_LEN, only_if=mine):
                return new[ACCESS_KEY]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise BackendError("ChatGPT token refresh failed: the answer held no complete sign-in; tokens kept") from None
        except (keystore.Refused, OSError) as e:
            raise BackendError(f"the renewed ChatGPT sign-in could not be saved: {e}") from None
        _revoke(http, new[REFRESH_KEY], client)
    # signed out, or signed in again, while the server answered: what is saved now counts
    access, _ = _saved()
    if not access:
        raise BackendError("the ChatGPT sign-in changed while it was renewed; try again")
    return access


def logout(http=None) -> bool:
    refresh = keystore.take(*TOKENS).get(REFRESH_KEY)
    client = keystore.get(CLIENT_KEY)
    return not refresh or bool(client and _revoke(http, refresh, client))


def status() -> dict:
    return {"logged_in": bool(keystore.get(REFRESH_KEY)), "plan": None}


def cmd_login(ctx, args, console) -> int:
    if args.logout:
        ok = logout()
        console.print("signed out of ChatGPT" + ("" if ok else "; remote revocation was not confirmed"))
        return 0
    console.print("Sign in with ChatGPT: opening your browser; waiting for the answer on 127.0.0.1")
    login(show=lambda url: console.print(f"if no browser opened, visit:\n{url}", soft_wrap=True))
    console.print("signed in to ChatGPT")
    return 0


def register(sub) -> None:
    for verb in ("login", "logout"):
        lg = sub.add_parser(verb, help=f"{'sign in to' if verb == 'login' else 'sign out of'} a subscription "
                                       "(Sign in with ChatGPT)")
        lg.add_argument("provider", choices=["chatgpt"])
        lg.set_defaults(fn=cmd_login, logout=verb == "logout")
