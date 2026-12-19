from __future__ import annotations

import ipaddress
import os
import re
import shlex
import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

ENV = "BUCEPHALUS_TESTGUARD"
DENIED = frozenset({"claude", "codex", "gh", "ollama", "docker", "npm", "npx"})
SHELLS = frozenset({"cmd", "sh", "bash", "zsh", "dash", "powershell", "pwsh"})
NEVER = 11434
CLOSED = frozenset({NEVER, 11435, 1234})
FIRST_EPHEMERAL = 32768
SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1", ".sh")
WORDS = re.compile(r"[\s\"'&|;()<>]+")


class Blocked(PermissionError):
    pass


@dataclass
class State:
    on: bool = False
    exes: set[str] = field(default_factory=set)
    ports: set[int] = field(default_factory=set)
    network: bool = False
    db_roots: tuple[Path, ...] = ()
    log: str | None = None
    hits: list[str] = field(default_factory=list)


state = State()
_installed = False


def stem(token: str) -> str:
    name = re.split(r"[\\/]", token.strip().strip("\"'"))[-1].lower()
    for s in SUFFIXES:
        if name.endswith(s):
            return name[: -len(s)]
    return name


def _path_of(env) -> str | None:
    env = os.environ if env is None else env
    return next((v for k, v in env.items() if k.upper() == "PATH"), None)


def _names(token: str, env) -> set[str]:
    out = {stem(token)}
    bare = token.strip().strip("\"'")
    found = bare if re.search(r"[\\/]", bare) else shutil.which(bare, path=_path_of(env))
    if found:
        out.add(stem(os.path.realpath(found)))
    return out


def _split(args) -> list[str]:
    if isinstance(args, (str, bytes, os.PathLike)):
        line = os.fsdecode(args)
        try:
            return [t.strip("\"") for t in shlex.split(line, posix=False)]
        except ValueError:
            return line.split()
    return [os.fsdecode(a) for a in args]


def program_denied(executable, args, env=None, shell: bool = False) -> str | None:
    toks = _split(args)
    first = os.fsdecode(executable) if executable else (toks[0] if toks else "")
    words = [first]
    if shell or stem(first) in SHELLS:
        words += [w for t in toks for w in WORDS.split(t)]
    for w in filter(None, words):
        hit = (_names(w, env) & DENIED) - state.exes
        if hit:
            return f"started {sorted(hit)[0]} ({w})"
    return None


def _is_loopback(host) -> bool:
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def _is_literal(host) -> bool:
    try:
        ipaddress.ip_address(str(host).split("%")[0])
        return True
    except ValueError:
        return False


def _local_name(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, ""):
        return True
    h = str(host).lower().rstrip(".")
    return h == "localhost" or h == socket.gethostname().lower() or _is_literal(h)


def connect_denied(address) -> str | None:
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    host, port = address[0], address[1]
    if port == NEVER:
        return f"connected to {host}:{port}, the user's own Ollama"
    if state.network or port in state.ports:
        return None
    if not _is_loopback(host):
        return f"connected to {host}:{port}"
    if port in CLOSED or port < FIRST_EPHEMERAL:
        return f"connected to {host}:{port}, a fixed local port"
    return None


def lookup_denied(host) -> str | None:
    if state.network or _local_name(host):
        return None
    return f"looked up {host!r}"


def db_denied(database) -> str | None:
    if database is None:
        return None
    name = os.fsdecode(database) if isinstance(database, (bytes, os.PathLike)) else str(database)
    if name in ("", ":memory:") or name.startswith("file::memory:") or "mode=memory" in name:
        return None
    if name.startswith("file:"):
        name = name[5:].split("?", 1)[0].lstrip("/") if os.name == "nt" else name[5:].split("?", 1)[0]
    p = os.path.normcase(os.path.abspath(name))
    for root in state.db_roots:
        r = os.path.normcase(str(root))
        if p == r or p.startswith(r.rstrip(os.sep) + os.sep):
            return f"opened the database {os.path.abspath(name)}, inside {root}"
    return None


def _check(event: str, args) -> str | None:
    if event == "subprocess.Popen":
        return program_denied(args[0], args[1], args[3])
    if event in ("os.exec", "os.posix_spawn"):
        return program_denied(args[0], args[1], args[2])
    if event == "os.spawn":
        return program_denied(args[1], args[2], args[3])
    if event == "os.system":
        return program_denied(None, args[0], shell=True)
    if event == "os.startfile":
        return f"os.startfile({args[0]!r})"
    if event in ("socket.connect", "socket.sendto"):
        return connect_denied(args[1])
    if event in ("socket.getaddrinfo", "socket.gethostbyname"):
        return lookup_denied(args[0])
    if event == "socket.gethostbyaddr":
        return None if _local_name(args[0]) else lookup_denied(args[0])
    if event == "socket.getnameinfo":
        return None if _local_name(args[0][0]) else lookup_denied(args[0][0])
    if event == "sqlite3.connect":
        return db_denied(args[0])
    return None


def block(why: str):
    state.hits.append(why)
    if state.log:
        try:
            with open(state.log, "a", encoding="utf-8") as f:
                f.write(f"pid {os.getpid()}: {why}\n")
        except OSError:
            pass
    raise Blocked(f"test sandbox: {why}")


def _hook(event: str, args) -> None:
    if not state.on or not event.startswith(("subprocess", "os.", "socket.", "sqlite3.")):
        return
    why = _check(event, args)
    if why:
        block(why)


def install() -> None:
    global _installed
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True


def from_env(env=os.environ) -> None:
    state.log = env.get(f"{ENV}_LOG") or None
    state.exes = set(filter(None, env.get(f"{ENV}_EXES", "").split(",")))
    state.ports = {int(p) for p in env.get(f"{ENV}_PORTS", "").split(",") if p}
    state.network = env.get(f"{ENV}_NETWORK") == "1"
    state.db_roots = tuple(Path(p) for p in env.get(f"{ENV}_DBROOTS", "").split(os.pathsep) if p)
    install()
    state.on = True


def to_env(env) -> None:
    env[ENV] = "1"
    env[f"{ENV}_LOG"] = state.log or ""
    env[f"{ENV}_EXES"] = ",".join(sorted(state.exes))
    env[f"{ENV}_PORTS"] = ",".join(map(str, sorted(state.ports)))
    env[f"{ENV}_NETWORK"] = "1" if state.network else ""
    env[f"{ENV}_DBROOTS"] = os.pathsep.join(map(str, state.db_roots))
