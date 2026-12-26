from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .paths import replace_file, sync_root, user_config_dir

MAX_LEN = 512
GITHUB_APP_KEY = "BUCEPHALUS_GITHUB_APP_KEY"
ANTHROPIC_KEY = "ANTHROPIC_API_KEY"


class Refused(Exception):
    ...


class SyncedFolder(Refused):
    ...


class Unreadable(Refused):
    ...


def path() -> Path:
    return user_config_dir() / "keys.json"


def _load() -> dict:
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise _unreadable(type(e).__name__) from None
    if not isinstance(d, dict):
        raise _unreadable("not a JSON object")
    return d


def _unreadable(why: str) -> Unreadable:
    return Unreadable(f"{path()} could not be read ({why}), so nothing was saved and the file is as it was. Try again; "
                      "if this stays, repair the file, or move it away and enter your keys again.")


def _read() -> dict[str, str]:
    try:
        return {k: v for k, v in _load().items() if isinstance(v, str)}
    except Unreadable:
        return {}


def get(name: str) -> str | None:
    return (os.environ.get(name) or _read().get(name) or "").strip() or None


def names() -> list[str]:
    return list(_read())


def source(name: str) -> str | None:
    return "environment" if os.environ.get(name) else "console" if _read().get(name) else None


def key_name(backend) -> str | None:
    return backend.api_key_env or (ANTHROPIC_KEY if backend.kind == "anthropic" else None)


def declared(cfg) -> dict[str, str]:
    users: dict[str, list[str]] = {}
    for n, b in cfg.backends.items():
        if name := key_name(b):
            users.setdefault(name, []).append(f"backend {n}")
    return {cfg.channels.telegram.token_env: "the Telegram bot", **{k: ", ".join(v) for k, v in users.items()}}


_retired: set[str] = set()
_live = None


def watch(cfg) -> None:
    global _live
    if _live is not None:
        _retired.update(declared(_live))
    _live = cfg


def scrubbed(env: dict[str, str]) -> dict[str, str]:
    drop = {k.upper() for k in (GITHUB_APP_KEY, *_read(), *_retired, *(declared(_live) if _live is not None else ()))}
    return {k: v for k, v in env.items() if k.upper() not in drop and not k.upper().startswith("ANTHROPIC_")}


@contextmanager
def _changing():
    from .runlock import RunLock, RunLockBusy

    p = path()
    if sync_root(p.parent):
        raise SyncedFolder(f"{p.parent} is inside a synced folder; keys must not leave this machine. "
                           "Set BUCEPHALUS_CONFIG_DIR to a local folder.")
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p.parent, 0o700)
    lock = RunLock(p.with_name(".keys.lock"), label="key file", wait_s=10)
    try:
        lock.acquire()
    except RunLockBusy as e:
        raise Refused(str(e)) from None
    try:
        d = _load()
        yield d
        _write(p, d)
    finally:
        lock.release()


def _write(p: Path, d: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix="keys-", suffix=".part", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        replace_file(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def put(name: str, value: str, limit: int = MAX_LEN) -> None:
    put_all({name: value}, limit)


def put_all(new: dict[str, str], limit: int = MAX_LEN, only_if: tuple[str, str] | None = None) -> bool:
    new = {k: v.strip() for k, v in new.items()}
    if any(not v or len(v) > limit or "\n" in v or "\r" in v for v in new.values()):
        raise ValueError(f"a key is one line of 1 to {limit} characters")
    with _changing() as d:
        if only_if and d.get(only_if[0]) != only_if[1]:
            return False
        d.update(new)
    return True


def take(*names: str, only_if: tuple[str, str] | None = None) -> dict[str, str]:
    with _changing() as d:
        if only_if and d.get(only_if[0]) != only_if[1]:
            return {}
        return {k: d.pop(k) for k in names if k in d}


def remove(name: str) -> None:
    take(name)
