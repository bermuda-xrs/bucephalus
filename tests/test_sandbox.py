from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
from pathlib import Path

import pytest

import sandbox

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _guarded():
    assert sandbox.active(), "the sandbox is off: not trying anything real"


@pytest.mark.parametrize("argv", [
    ["claude", "--version"],
    [str(sandbox.REAL_HOME / ".local" / "bin" / "claude.exe"), "--version"],
    [str(sandbox.REAL_HOME / ".local" / "bin" / "claude"), "--version"],
    ["gh", "auth", "status"],
    ["ollama", "list"],
], ids=["claude-by-name", "claude-exe-in-home", "claude-in-home", "gh", "ollama"])
def test_starting_a_real_program_is_blocked(argv):
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        subprocess.run(argv, capture_output=True, timeout=5)
    assert got and Path(argv[0]).stem in got[0]


def test_a_shell_line_naming_a_real_program_is_blocked():
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        subprocess.run("echo hi && claude --version", shell=True, capture_output=True, timeout=5)
    assert got


def test_os_system_and_startfile_and_the_browser_are_blocked():
    import webbrowser

    with sandbox.expect_blocked() as got:
        with pytest.raises(sandbox.Blocked):
            os.system("gh auth status")
        with pytest.raises(sandbox.Blocked):
            webbrowser.open("https://example.com/")
        if hasattr(os, "startfile"):
            with pytest.raises(sandbox.Blocked):
                os.startfile("https://example.com/")
    assert len(got) == (3 if hasattr(os, "startfile") else 2)


def test_the_users_ollama_port_is_blocked():
    with sandbox.expect_blocked() as got, pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 11434), timeout=1)
    assert got and "11434" in got[0]


@pytest.mark.parametrize("port", [11435, 1234, 80])
def test_other_fixed_local_ports_are_blocked(port):
    with sandbox.expect_blocked() as got, pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)
    assert got and str(port) in got[0]


def test_a_public_host_is_blocked_by_name_and_by_address():
    with sandbox.expect_blocked() as got:
        with pytest.raises(OSError):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(OSError):
            socket.create_connection(("93.184.215.14", 443), timeout=1)
    assert len(got) == 2 and "example.com" in got[0]


def test_loopback_on_an_ephemeral_port_is_allowed():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        socket.create_connection(srv.getsockname(), timeout=2).close()
    assert socket.getaddrinfo("localhost", 0)


@pytest.mark.allow_port(1234)
def test_allow_port_opens_one_port():
    with sandbox.expect_blocked() as got:
        try:
            socket.create_connection(("127.0.0.1", 1234), timeout=0.5).close()
        except OSError:
            pass
    assert got == []


def test_allow_port_cannot_open_the_users_ollama(pytester):
    pytester.makepyfile("""
        import pytest
        @pytest.mark.allow_port(11434)
        def test_x():
            pass
    """)
    r = _inner(pytester)
    r.assert_outcomes(errors=1)
    r.stdout.fnmatch_lines(["*11434*"])


def test_opening_the_repo_database_is_blocked():
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        sqlite3.connect(ROOT / "agent.db")
    assert got and "agent.db" in got[0]


def test_opening_a_database_by_relative_path_from_the_repo_is_blocked(monkeypatch):
    monkeypatch.chdir(ROOT)
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        sqlite3.connect("agent.db")
    assert got


def test_a_database_in_tmp_is_allowed(tmp_path):
    sqlite3.connect(tmp_path / "x.db").close()
    sqlite3.connect(":memory:").close()


def test_a_real_program_on_path_is_a_logging_stub():
    import shutil

    exe = shutil.which("claude")
    assert exe and Path(exe).parent == sandbox.STUBS


def test_a_child_reaching_a_stub_fails_the_test(pytester):
    pytester.makepyfile("""
        import subprocess, sys
        def test_x():
            code = "import shutil, subprocess; subprocess.run([shutil.which('gh'), 'auth', 'status'])"
            subprocess.run([sys.executable, "-I", "-c", code])
    """)
    r = _inner(pytester)
    r.assert_outcomes(passed=1, errors=1)
    r.stdout.fnmatch_lines(["*gh*"])


def test_a_child_that_imports_agent_is_guarded_too(pytester):
    pytester.makepyfile("""
        import socket, subprocess, sys
        def test_x():
            code = ("import agent, socket\\n"
                    "try:\\n    socket.create_connection(('127.0.0.1', 11434), timeout=1)\\n"
                    "except OSError:\\n    pass\\n")
            r = subprocess.run([sys.executable, "-c", code])
            assert r.returncode == 0
    """)
    r = _inner(pytester)
    r.assert_outcomes(passed=1, errors=1)
    r.stdout.fnmatch_lines(["*11434*"])


def test_a_swallowed_block_still_fails_the_test(pytester):
    pytester.makepyfile("""
        import socket
        def test_x():
            try:
                socket.create_connection(("127.0.0.1", 11434), timeout=1)
            except OSError:
                pass
    """)
    r = _inner(pytester)
    r.assert_outcomes(passed=1, errors=1)
    r.stdout.fnmatch_lines(["*11434*"])


def test_user_state_and_secrets_are_sealed():
    assert Path.home() != sandbox.REAL_HOME and Path.home().is_relative_to(sandbox.SCRATCH)
    for var in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GH_CONFIG_DIR", "ANTHROPIC_CONFIG_DIR",
                "WIN_PD_OVERRIDE_LOCAL_APPDATA", "WIN_PD_OVERRIDE_APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        assert Path(os.environ[var]).is_relative_to(sandbox.SCRATCH), var
    assert not [k for k in os.environ if sandbox.secret(k)]
    assert os.environ["GIT_ALLOW_PROTOCOL"] == "file" and os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    import platformdirs

    assert Path(platformdirs.user_config_dir("bucephalus")).is_relative_to(sandbox.SCRATCH)


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE",
                                  "GH_TOKEN", "GITHUB_TOKEN", "BUCEPHALUS_TELEGRAM_TOKEN", "XAI_API_KEY",
                                  "SOME_SECRET", "HTTPS_PROXY", "http_proxy", "ANTHROPIC_BASE_URL"])
def test_secret_names(name):
    assert sandbox.secret(name)


@pytest.mark.parametrize("name", ["PATH", "HOME", "BUCEPHALUS_DATA_DIR", "BUCEPHALUS_LIVE", "TOKENIZERS_PARALLELISM"])
def test_ordinary_names_are_not_secrets(name):
    assert not sandbox.secret(name)


def test_git_cannot_reach_a_remote(tmp_path):
    r = subprocess.run(["git", "ls-remote", "https://github.com/bermuda-xrs/bucephalus.git"],
                       capture_output=True, text=True, cwd=tmp_path, timeout=30)
    assert r.returncode != 0 and "not allowed" in r.stderr.lower(), r.stderr


def test_an_env_change_does_not_leak_into_the_next_test_part_one():
    os.environ["BUCEPHALUS_SANDBOX_LEAK"] = "1"


def test_an_env_change_does_not_leak_into_the_next_test_part_two():
    assert "BUCEPHALUS_SANDBOX_LEAK" not in os.environ


def test_relabelling_a_mock_never_reaches_the_config(ctx):
    ctx.backends["cloud"].cfg.kind = "claude_cli"
    assert ctx.config.backends["cloud"].kind == "mock"
    assert ctx.backends["cloud"].cfg is not ctx.config.backends["cloud"]


def test_find_claude_never_falls_back_in_tests():
    assert os.environ["BUCEPHALUS_NO_CLI_FALLBACK"] == "1"


def test_live_tests_are_skipped_without_live(pytester):
    pytester.makepyfile("""
        import pytest
        @pytest.mark.live
        def test_x():
            pass
    """)
    r = _inner(pytester, BUCEPHALUS_LIVE="")
    r.assert_outcomes(skipped=1)


def _inner(pytester, **env):
    pytester.makeconftest((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    for name in ("sandbox.py", "browser_console.py", "lost_worker.py"):
        (pytester.path / name).write_text((ROOT / "tests" / name).read_text(encoding="utf-8"), encoding="utf-8")
    mp = pytest.MonkeyPatch()
    for k, v in {**env, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(pytester.path)])}.items():
        mp.setenv(k, v)
    try:
        return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:xdist",
                                             "--rootdir", str(pytester.path), timeout=120)
    finally:
        mp.undo()
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:xdist",
                                         "--rootdir", str(pytester.path), timeout=120)

