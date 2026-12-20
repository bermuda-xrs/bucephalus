from __future__ import annotations

import atexit
import contextlib
import os
import re
import shutil
import sys
import tempfile
import webbrowser
from pathlib import Path

import platformdirs
import pytest

from agent import testguard
from agent.testguard import Blocked  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
REAL_HOME = Path.home()
SCRATCH = Path(tempfile.mkdtemp(prefix="bucephalus_sandbox_"))
STUBS = SCRATCH / "bin"
LOG = SCRATCH / "blocked.log"
HOME = SCRATCH / "home"
KEPT: dict[str, str] = {}
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)

SEALED = {
    "HOME": HOME, "USERPROFILE": HOME,
    "CLAUDE_CONFIG_DIR": HOME / ".claude", "CODEX_HOME": HOME / ".codex", "GROK_HOME": HOME / ".grok", "GH_CONFIG_DIR": HOME / ".config" / "gh",
    "ANTHROPIC_CONFIG_DIR": HOME / ".anthropic",
    "WIN_PD_OVERRIDE_LOCAL_APPDATA": HOME / "AppData" / "Local", "LOCALAPPDATA": HOME / "AppData" / "Local",
    "WIN_PD_OVERRIDE_APPDATA": HOME / "AppData" / "Roaming", "APPDATA": HOME / "AppData" / "Roaming",
    "XDG_CONFIG_HOME": HOME / ".config", "XDG_DATA_HOME": HOME / ".local" / "share",
    "XDG_CACHE_HOME": HOME / ".cache", "XDG_STATE_HOME": HOME / ".local" / "state",
}
GIT = {"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
       "GIT_CONFIG_GLOBAL": str(SCRATCH / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
_SECRET = re.compile(r"^(ANTHROPIC_|OPENAI_|CLAUDE_CODE_|COPILOT_|GITHUB_COPILOT_|XAI_|GROK_AUTH_|GROK_OIDC_)|^GROK_CLI_CHAT_PROXY_BASE_URL$|^(CLAUDECODE|GH_TOKEN|GITHUB_TOKEN|GH_ENTERPRISE_TOKEN)$"
                     r"|_API_KEY$|_TOKEN$|SECRET|PASSWORD|^(HTTPS?|ALL|NO|FTP)_PROXY$", re.I)


def secret(name: str) -> bool:
    return name.upper() not in SEALED and bool(_SECRET.search(name))


def _main_checkout() -> Path | None:
    dot = REPO / ".git"
    if dot.is_file():
        line = dot.read_text(encoding="utf-8").strip()
        if line.startswith("gitdir:"):
            return Path(line[7:].strip()).resolve().parents[2]
    return None


def _real_dirs() -> list[Path]:
    dirs = [Path(f(app)) for app in ("bucephalus", "alpha-test-1")
            for f in (platformdirs.user_data_dir, platformdirs.user_config_dir)]
    return list(dict.fromkeys(dirs))


REAL_DIRS = _real_dirs()
CHECKOUTS = list(dict.fromkeys(p for p in (REPO, _main_checkout()) if p))


def _stub(name: str) -> None:
    fallback = str(LOG)
    if os.name == "nt":
        try:
            from pip._vendor.distlib.scripts import ScriptMaker
        except ImportError:
            (STUBS / f"{name}.cmd").write_text(
                f'@echo off\r\necho stub {name} started %*>>"{fallback}"\r\nexit /b 97\r\n', encoding="utf-8")
            return
        maker = ScriptMaker(None, str(STUBS))
        maker.executable = sys.executable
        maker.variants = {""}
        maker.script_template = (
            "import os, sys\n"
            "log = os.environ.get('BUCEPHALUS_TESTGUARD_LOG') or " + repr(fallback) + "\n"
            "with open(log, 'a', encoding='utf-8') as f:\n"
            "    f.write('pid ' + str(os.getpid()) + ': started stub " + name + " ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(97)\n")
        maker.make(f"{name} = stub:main")
        return
    p = STUBS / name
    p.write_text("#!/bin/sh\nprintf 'pid %s: started stub " + name + " %s\\n' \"$$\" \"$*\" >> "
                 "\"${BUCEPHALUS_TESTGUARD_LOG:-" + fallback + "}\"\nexit 97\n", encoding="utf-8")
    p.chmod(0o755)


def _browser(*args, **kwargs):
    if testguard.state.on:
        testguard.block(f"opened a browser at {args[0] if args else kwargs.get('url')!r}")
    return False


def seal() -> None:
    for k in [k for k in os.environ if secret(k)]:
        KEPT[k] = os.environ.pop(k)
    for k, v in SEALED.items():
        v.mkdir(parents=True, exist_ok=True)
        os.environ[k] = str(v)
    (SCRATCH / "gitconfig").write_text("", encoding="utf-8")
    os.environ.update(GIT)
    os.environ["BUCEPHALUS_NO_CLI_FALLBACK"] = "1"
    STUBS.mkdir()
    for name in sorted(testguard.DENIED):
        _stub(name)
    os.environ["PATH"] = str(STUBS) + os.pathsep + os.environ.get("PATH", "")
    LOG.write_text("", encoding="utf-8")
    webbrowser.open = webbrowser.open_new = webbrowser.open_new_tab = _browser
    st = testguard.state
    st.log = str(LOG)
    st.db_roots = (*CHECKOUTS, *REAL_DIRS, REAL_HOME / ".claude")
    _reset()
    testguard.install()
    st.on = True


def _reset() -> None:
    st = testguard.state
    st.exes, st.ports, st.network = set(), set(), False
    st.hits = []
    _export()


def _export() -> None:
    st, env = testguard.state, testguard.ENV
    os.environ.update({env: "1", f"{env}_LOG": st.log or "", f"{env}_EXES": ",".join(sorted(st.exes)),
                       f"{env}_PORTS": ",".join(map(str, sorted(st.ports))), f"{env}_NETWORK": "1" if st.network else "",
                       f"{env}_DBROOTS": os.pathsep.join(map(str, st.db_roots))})


def active() -> bool:
    st = testguard.state
    return testguard._installed and st.on and st.log == str(LOG) and bool(st.db_roots)  # noqa: SLF001


def drain() -> list[str]:
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    LOG.write_text("", encoding="utf-8")
    testguard.state.hits = []
    return lines


@contextlib.contextmanager
def expect_blocked():
    got: list[str] = []
    try:
        yield got
    finally:
        got += drain()


def live(config) -> bool:
    return bool(config.getoption("--live")) or os.environ.get("BUCEPHALUS_LIVE") == "1"


@contextlib.contextmanager
def guarded(item):
    ports = {int(a) for m in item.iter_markers("allow_port") for a in m.args}
    if testguard.NEVER in ports:
        pytest.fail(f"allow_port({testguard.NEVER}): the user's own Ollama is never allowed", pytrace=False)
    saved = dict(os.environ)
    st = testguard.state
    st.exes = {a for m in item.iter_markers("real_exe") for a in m.args}
    st.ports = ports
    st.network = item.get_closest_marker("network") is not None
    drain()
    _export()
    if item.get_closest_marker("live") is not None:
        os.environ.update(KEPT)
    try:
        yield
    finally:
        hits = drain()
        if os.environ != saved:
            os.environ.clear()
            os.environ.update(saved)
        _reset()
        if hits:
            pytest.fail("the test sandbox blocked:\n  " + "\n  ".join(dict.fromkeys(hits)), pytrace=False)


def _snapshot() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    files = [p for c in CHECKOUTS for p in c.glob("agent.db*")]
    files += [p for d in REAL_DIRS if d.is_dir() for p in d.rglob("*") if p.is_file()]
    for p in files:
        with contextlib.suppress(OSError):
            s = p.stat()
            out[str(p)] = (s.st_size, s.st_mtime_ns)
    return out


def changed(before: dict, after: dict) -> list[str]:
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


BEFORE = _snapshot()
seal()
