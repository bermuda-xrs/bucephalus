from __future__ import annotations

import base64
import hashlib
import ipaddress
import secrets
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from . import keystore
from .models.base import BackendError, NotLoggedIn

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
CLIENT_KEY, HOST_KEY = "SIWC_CLIENT_ID", "SIWC_HOST_ID"
TOKEN_LEN = 16384
SKEW_S = 300
LOGIN = "not signed in to ChatGPT: run `bucephalus login chatgpt`, then try again"
_lock = threading.Lock()  # ponytail: per-process; two processes refreshing at once can race the rotating token


class SiwcError(RuntimeError):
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
    if not secrets.compare_digest(q.get("state", ""), state):
        raise SiwcError("callback state does not match this sign-in; refused")
    if "error" in q:
        raise SiwcError(f"sign-in stopped: {q['error']}")
    if not q.get("code"):
        raise SiwcError("callback carried no code")
    return {k: q[k] for k in ("code", "state", "client_id") if k in q}


class Listener:
    def __init__(self, state: str):
        self.state, self.result, self.error = state, None, None
        self.done = threading.Event()
        me = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                peer = self.client_address[0]
                if not _loopback(peer) or urlsplit(self.path).path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                try:
                    me.result = parse_callback(peer, self.path, me.state)
                    msg = "Signed in to ChatGPT. You can close this tab."
                except SiwcError as e:
                    me.error, msg = e, "Sign-in failed. Return to Bucephalus."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(msg.encode())
                me.done.set()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.timeout = 0.2
        self.redirect_uri = f"http://127.0.0.1:{self.server.server_address[1]}{CALLBACK_PATH}"

    def __enter__(self):
        self._t = threading.Thread(target=self._serve, daemon=True)
        self._t.start()
        return self

    def _serve(self):
        while not self.done.is_set():
            self.server.handle_request()

    def wait(self, timeout: float) -> dict:
        if not self.done.wait(timeout):
            raise SiwcError("no answer from the browser in time; sign-in abandoned")
        if self.error:
            raise self.error
        return self.result

    def __exit__(self, *a):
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


def _store(tok: dict) -> None:
    keystore.put(ACCESS_KEY, tok["access_token"], limit=TOKEN_LEN)
    keystore.put(REFRESH_KEY, tok["refresh_token"], limit=TOKEN_LEN)
    keystore.put(EXPIRES_KEY, str(int(time.time() + int(tok.get("expires_in") or 3600))))


def _clear() -> None:
    for k in (ACCESS_KEY, REFRESH_KEY, EXPIRES_KEY):
        keystore.remove(k)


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
    _store(tok)


def bearer(http=None) -> str:
    with _lock:
        access, refresh = keystore.get(ACCESS_KEY), keystore.get(REFRESH_KEY)
        if not refresh or not access:
            raise NotLoggedIn(LOGIN)
        if int(keystore.get(EXPIRES_KEY) or 0) - time.time() > SKEW_S:
            return access
        try:
            r = _http(http).post(TOKEN_URL, data={"grant_type": "refresh_token",
                                                  "client_id": keystore.get(CLIENT_KEY) or "",
                                                  "refresh_token": refresh, "resource": RESOURCE}, timeout=30)
        except Exception as e:  # noqa: BLE001
            raise BackendError(f"ChatGPT token refresh failed ({type(e).__name__}); tokens kept") from None
        if 400 <= r.status_code < 500:
            _clear()
            raise NotLoggedIn(f"ChatGPT sign-in expired ({_code(r) or r.status_code}): "
                              "run `bucephalus login chatgpt`, then try again")
        if r.status_code != 200:
            raise BackendError(f"ChatGPT token refresh failed: HTTP {r.status_code}; tokens kept")
        _store(r.json())
        return keystore.get(ACCESS_KEY) or ""


def logout(http=None) -> bool:
    refresh, client = keystore.get(REFRESH_KEY), keystore.get(CLIENT_KEY)
    ok = not refresh
    if refresh and client:
        try:
            ok = _http(http).post(REVOKE_URL, data={"token": refresh, "token_type_hint": "refresh_token",
                                                    "client_id": client}, timeout=30).status_code == 200
        except Exception:  # noqa: BLE001
            ok = False
    _clear()
    return ok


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
