from __future__ import annotations

import base64
import json
import threading
import time
from datetime import datetime

import httpx

from .. import keystore
from ..gitmode import GitModeError

KEY = keystore.GITHUB_APP_KEY
DOC = "docs/GITHUB_APP.md"
API = "https://api.github.com"
MARGIN_S = 300
KEY_LIMIT = 8192
TRANSPORT: httpx.BaseTransport | None = None
now = time.time

_cache: dict[tuple[str, str], tuple[str, float]] = {}
_lock = threading.Lock()


class AppSetupError(GitModeError):
    pass


def _setup(problem: str) -> AppSetupError:
    return AppSetupError(f"GitHub App: {problem}. See {DOC}.")


def store_key(pem: str) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    try:
        k = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError):
        raise _setup("that file is not an unencrypted PEM private key") from None
    if not isinstance(k, rsa.RSAPrivateKey):
        raise _setup("the App key must be an RSA key")
    der = k.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    keystore.put(KEY, base64.b64encode(der).decode(), limit=KEY_LIMIT)


def _private_key():
    from cryptography.hazmat.primitives import serialization

    v = keystore.get(KEY)
    if not v:
        raise _setup(f"the private key is missing (keystore name {KEY})")
    try:
        return serialization.load_der_private_key(base64.b64decode(v), password=None)
    except (ValueError, TypeError):
        raise _setup(f"the private key under {KEY} does not load; store it again") from None


def wanted(policy) -> bool:
    return bool(policy.app_id or policy.installation_id or keystore.get(KEY))


def ready(policy) -> None:
    for name in ("app_id", "installation_id"):
        if not getattr(policy, name):
            raise _setup(f"github.{name} is missing from the config")
    _private_key()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(app_id: int, at: float) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps({"iat": int(at) - 60, "exp": int(at) + 540, "iss": str(app_id)}).encode())
    sig = _private_key().sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def _mint(policy, repo: str) -> tuple[str, float]:
    owner, _, name = repo.partition("/")
    if not owner or not name:
        raise _setup(f"{repo!r} is not owner/repo")
    headers = {"Authorization": f"Bearer {jwt(policy.app_id, now())}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    url = f"{API}/app/installations/{policy.installation_id}/access_tokens"
    try:
        with httpx.Client(transport=TRANSPORT, timeout=30) as http:
            r = http.post(url, headers=headers, json={"repositories": [name]})
    except httpx.HTTPError as e:
        raise _setup(f"could not reach GitHub to mint a token ({type(e).__name__})") from None
    if r.status_code != 201:
        raise _setup(f"GitHub refused the installation token ({r.status_code}); check github.app_id, "
                     f"github.installation_id and that the App is installed on {repo}")
    d = r.json()
    got = sorted(str(x.get("full_name", "")).lower() for x in d.get("repositories") or [])
    if got != [repo.lower()]:
        raise _setup(f"GitHub returned a token for {got or 'every repo'}, not just {repo}")
    return str(d["token"]), datetime.fromisoformat(str(d["expires_at"]).replace("Z", "+00:00")).timestamp()


def token(policy, task_id: str, repo: str) -> str:
    k = (task_id, repo.lower())
    with _lock:
        hit = _cache.get(k)
        if hit and hit[1] - MARGIN_S > now():
            return hit[0]
        _cache[k] = _mint(policy, repo)
        return _cache[k][0]


def forget(task_id: str | None = None) -> None:
    with _lock:
        for k in [k for k in _cache if task_id is None or k[0] == task_id]:
            del _cache[k]
