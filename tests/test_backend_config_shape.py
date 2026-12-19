from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent.config import BackendConfig, config_from_raw, ignored_keys  # noqa: E402
from agent.models import claude_cli  # noqa: E402

OLD = """
backends:
  cloud:
    kind: claude_cli
    model: sonnet
    command: [py, fake.py]
    config_dir: C:/login
    claude_telemetry: true
    read_idle_s: 7.5
"""

NEW = """
backends:
  cloud:
    kind: claude_cli
    model: sonnet
    claude_cli:
      command: [py, fake.py]
      config_dir: C:/login
      claude_telemetry: true
      read_idle_s: 7.5
"""


def load(text: str):
    raw = yaml.safe_load(text)
    raw.setdefault("autonomy", {"auto_review": False})
    return config_from_raw(raw)


@pytest.mark.parametrize("text", [OLD, NEW], ids=["flat", "nested"])
def test_claude_cli_settings_load_in_either_shape(text):
    c = load(text)
    b = c.backends["cloud"]
    assert ignored_keys(c) == []
    assert claude_cli.find_claude(b) == ["py", "fake.py"]
    env = claude_cli.child_env(b)
    assert env["CLAUDE_CONFIG_DIR"] == "C:/login"
    assert b.claude_cli.read_idle_s == 7.5 and b.claude_cli.claude_telemetry is True


def test_claude_cli_defaults():
    b = BackendConfig(kind="claude_cli", model="sonnet")
    env = claude_cli.child_env(b)
    assert all(env[k] == v for k, v in claude_cli.QUIET.items())
    assert "CLAUDE_CONFIG_DIR" not in env or env["CLAUDE_CONFIG_DIR"] == claude_cli.os.environ.get("CLAUDE_CONFIG_DIR")
    assert b.claude_cli.command is None and b.claude_cli.read_idle_s == 180.0


def test_old_flat_kwargs_still_build_a_claude_cli_backend():
    b = BackendConfig(kind="claude_cli", model="sonnet", command="claude", read_idle_s=1.0)
    assert claude_cli.find_claude(b) == ["claude"] and b.claude_cli.read_idle_s == 1.0


def test_a_built_options_object_is_accepted():
    from agent.config import ClaudeCliOptions

    b = BackendConfig(kind="claude_cli", model="sonnet", claude_cli=ClaudeCliOptions(read_idle_s=2.0))
    assert b.claude_cli.read_idle_s == 2.0 and b.claude_cli.command is None


def test_other_backends_cannot_carry_claude_cli_settings():
    c = load("""
backends:
  cloud:
    kind: openai
    model: m
    base_url: http://localhost:9/v1
    command: claude
    read_idle_s: 3
""")
    b = c.backends["cloud"]
    assert sorted(ignored_keys(c)) == ["backends.cloud.command", "backends.cloud.read_idle_s"]
    assert b.claude_cli is None and "command" not in b.model_dump()
    with pytest.raises(ValueError, match="claude_cli"):
        BackendConfig(kind="openai", model="m", claude_cli={"command": "claude"})


def test_the_users_local_config_loads_with_nothing_ignored():
    c = load((ROOT / "config.local.yaml").read_text(encoding="utf-8"))
    assert c.backends and ignored_keys(c) == []
