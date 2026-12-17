from __future__ import annotations

import subprocess

import pytest

from agent import gitmode
from agent.config import BackendConfig
from agent.models import claude_cli, local

SECRET = "DECLARED_PROVIDER_KEY"


@pytest.fixture
def declared(ctx, monkeypatch):
    ctx.config.backends["cloud"].api_key_env = SECRET
    monkeypatch.setenv(SECRET, "s3cret")
    monkeypatch.setenv(ctx.config.channels.telegram.token_env, "s3cret")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "s3cret")
    return [SECRET, ctx.config.channels.telegram.token_env, "ANTHROPIC_BASE_URL"]


def _leaks(env: dict, names: list[str]) -> list[str]:
    return [k for k in names if k in env] + [k for k, v in env.items() if v == "s3cret"]


def test_git_never_sees_a_declared_secret(declared, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(gitmode, "attr_source_honoured", lambda: True)
    monkeypatch.setattr(gitmode.subprocess, "run", lambda *a, **k: seen.update(k["env"]) or
                        subprocess.CompletedProcess(a[0], 0, "", ""))
    gitmode._git(tmp_path, "status")
    assert seen and _leaks(seen, declared) == []


def test_the_ollama_server_never_sees_a_declared_secret(declared, monkeypatch, tmp_path):
    seen = {}

    class Proc:
        def poll(self):
            return 1

    monkeypatch.setattr(local, "is_up", lambda e: False)
    monkeypatch.setattr(local.shutil, "which", lambda n: "ollama")
    monkeypatch.setattr(local.subprocess, "Popen", lambda *a, **k: seen.update(k["env"]) or Proc())
    with pytest.raises(local.Refused):
        local.start_server("http://127.0.0.1:11999", tmp_path, wait_s=0.1)
    assert seen and _leaks(seen, declared) == []


def test_the_claude_child_never_sees_a_declared_secret(declared):
    env = claude_cli.child_env(BackendConfig(kind="claude_cli", model="opus"))
    assert _leaks(env, declared) == []
    assert env["DISABLE_AUTOUPDATER"] == "1"
