from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .. import proc
from ..platform import current
from ..github.notify import plain
from ..keystore import scrubbed
from .base import BackendError, Retryable, bare

USER_PORT = 11434
KEEP_ALIVE = "30m"
CONTEXT_LENGTH = "16384"
_owned: dict[str, subprocess.Popen] = {}
_starting = threading.Lock()


class Refused(Exception):
    def __init__(self, msg: str):
        super().__init__(bare(msg))


USER_OWN = f"the Ollama on {USER_PORT} is the user's own; it is never started, loaded or called from here"


def mine(endpoint: str, default_port: int = USER_PORT) -> str:
    if (urlparse(endpoint).port or default_port) == USER_PORT:
        raise Refused(USER_OWN)
    return endpoint


def server_of(cfg) -> str | None:
    if cfg.model_server != "ollama":
        return None
    url = (cfg.endpoint or cfg.base_url or f"http://localhost:{USER_PORT}").rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


def endpoints(backend_cfgs) -> list[str]:
    return sorted({s for s in map(server_of, backend_cfgs) if s})


def guard(endpoint: str, backend_cfgs) -> str:
    endpoint = mine(endpoint.rstrip("/"))
    if endpoint not in endpoints(backend_cfgs):
        raise Refused(f"{endpoint} is not a model server in this config")
    return endpoint


def is_up(endpoint: str) -> bool:
    mine(endpoint)
    try:
        return httpx.get(f"{endpoint}/api/tags", timeout=2.0).status_code == 200
    except httpx.HTTPError:
        return False


def status(endpoint: str) -> dict:
    out = {"endpoint": bare(endpoint), "up": False, "installed": [], "loaded": [],
           "owned": endpoint in _owned, "managed": (urlparse(endpoint).port or USER_PORT) != USER_PORT}
    if not out["managed"]:
        return out
    try:
        tags = httpx.get(f"{endpoint}/api/tags", timeout=2.0).json().get("models", [])
        ps = httpx.get(f"{endpoint}/api/ps", timeout=2.0).json().get("models", [])
    except (httpx.HTTPError, ValueError):
        return out
    out.update(up=True,
               installed=[{"name": m["name"], "bytes": m.get("size", 0)} for m in tags],
               loaded=[{"name": m["name"], "bytes": m.get("size", 0), "expires_at": m.get("expires_at"),
                        "context_length": m.get("context_length")} for m in ps])
    return out


def window_warning(loaded: list[dict], model: str, configured: int) -> dict | None:
    served = next((m.get("context_length") for m in loaded if m["name"] == model), None)
    if not served or served >= configured:
        return None
    return {"window": {"server": served, "configured": configured},
            "warning": (f"The server holds {served} tokens of context for {model}; the config budgets {configured}. "
                        f"Past {served} it drops the start of the prompt without an error. "
                        "Start the server with OLLAMA_CONTEXT_LENGTH at least that large (ollama-serve.ps1 sets it).")}


def shown_server(cfg) -> str | None:
    server = server_of(cfg)
    return server and bare(server)


def remote_host(server: str, model: str) -> str:
    # a cloud model can be copied to any name, so the server is asked: it names the other host in these fields
    try:
        r = httpx.post(f"{mine(server, 443 if urlparse(server).scheme == 'https' else 80)}/api/show", json={"model": model},
                       timeout=15.0)
        r.raise_for_status()
        said = r.json()
        return plain(said.get("remote_host") or said.get("remote_model") or "")
    except (Refused, httpx.HTTPError, ValueError, AttributeError) as e:
        status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else 0
        again = isinstance(e, httpx.TransportError) or status == 429 or status >= 500
        raise (Retryable if again else BackendError)(
            f"only local models are allowed, and {server} did not say whether {model} runs on it: {e}") from e


def installed(endpoint: str) -> list[str]:
    return [m["name"] for m in status(endpoint)["installed"]]


def start_server(endpoint: str, root: Path, wait_s: float = 30.0) -> None:
    u = urlparse(mine(endpoint))
    if is_up(endpoint):
        return
    with _starting:
        if not is_up(endpoint):
            _start(endpoint, u, root, wait_s)


def _start(endpoint: str, u, root: Path, wait_s: float) -> None:
    if u.hostname not in ("127.0.0.1", "localhost"):
        raise Refused(f"{endpoint} is not on this machine; start it there")
    p = _owned.get(endpoint)
    if p is None or p.poll() is not None:
        p = _owned[endpoint] = _launch(u, root)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if is_up(endpoint):
            return
        if p.poll() is not None:
            break
        time.sleep(0.3)
    raise Refused(f"the model server on {endpoint} did not start")


def _launch(u, root: Path) -> subprocess.Popen:
    exe = shutil.which("ollama")
    if not exe:
        raise Refused("ollama is not installed (https://ollama.com)")
    env = {**scrubbed(dict(os.environ)), "OLLAMA_HOST": f"127.0.0.1:{u.port}",
           "OLLAMA_KEEP_ALIVE": KEEP_ALIVE, "OLLAMA_CONTEXT_LENGTH": CONTEXT_LENGTH}
    models = os.environ.get("BUCEPHALUS_OLLAMA_MODELS") or Path(root).parent / "ollama-models"
    if Path(models).is_dir():
        env["OLLAMA_MODELS"] = str(models)
    return subprocess.Popen(  # noqa: S603
        [exe, "serve"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, **current.background_popen_flags())


def run(endpoint: str, model: str, root: Path, num_ctx: int | None = None) -> dict:
    start_server(endpoint, root)
    if model not in installed(endpoint):
        raise ValueError(f"{model} is not installed on {bare(endpoint)}; ollama pull it first")
    t0 = time.monotonic()
    body = {"model": model, "prompt": "", "keep_alive": KEEP_ALIVE, **({"options": {"num_ctx": num_ctx}} if num_ctx else {})}
    for attempt in (1, 2):
        try:
            httpx.post(f"{endpoint}/api/generate", json=body, timeout=600.0).raise_for_status()
            break
        except httpx.HTTPError:
            if attempt == 2:
                raise
    return {"model": model, "endpoint": bare(endpoint), "loaded": True, "seconds": round(time.monotonic() - t0, 2),
            "context_length": next((m.get("context_length") for m in status(endpoint)["loaded"]
                                    if m["name"] == model), None)}


def unload(endpoint: str, model: str) -> dict:
    mine(endpoint)
    httpx.post(f"{endpoint}/api/generate", json={"model": model, "keep_alive": 0},
               timeout=60.0).raise_for_status()
    return {"model": model, "loaded": False}


def stop_owned() -> None:
    while _owned:
        _, p = _owned.popitem()
        if p.poll() is None:
            proc.kill_tree(p.pid)


atexit.register(stop_owned)
