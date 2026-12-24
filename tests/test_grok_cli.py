from __future__ import annotations

import ast
import builtins
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent import keystore
from agent.config import BackendConfig, config_from_raw
from agent.models import grok_cli, stall
from agent.models.base import BackendError, NotLoggedIn, PlanLimit
from agent.models.grok_cli import GrokCliBackend
from agent.models.registry import build_backends

import sandbox

FAKE = Path(__file__).parent / "fixtures" / "fake_grok.py"
SRC = Path(__file__).resolve().parents[1] / "src" / "agent"
USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 40}


def text(t):
    return {"type": "text", "data": t}


def end(**kw):
    return {"type": "end", "stopReason": "end_turn", "sessionId": "s1", "requestId": "r1", "num_turns": 1,
            "usage": USAGE, "modelUsage": {"grok-4.6": {"inputTokens": 10, "outputTokens": 5}},
            "total_cost_usd": 0.0042, **kw}


def error(message):
    return {"type": "error", "message": message}


OK = [{"type": "thought", "data": "thinking"}, text("hel"), text("lo"),
      {"type": "usage", "messageId": "m1", "stopReason": "end_turn", "usage": USAGE}, end()]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("FAKE_GROK_DIR", str(d))

    def make(lines, **kw):
        (d / "script.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        cfg = BackendConfig(kind="grok_cli", command=[sys.executable, str(FAKE)], **kw)
        return GrokCliBackend("grok", cfg)
    make.dir = d
    make.call = lambda n=1: json.loads((d / f"call-{n}.json").read_text(encoding="utf-8"))
    make.calls = lambda: len(list(d.glob("call-*.json")))
    return make


def test_the_argv_uses_only_documented_headless_flags(fake):
    fake(OK).complete("PREFIX", "tail")
    c = fake.call()
    d = Path(c["cwd"])
    assert c["argv"] == [
        "--prompt-file", str(d / "prompt.md"), "--verbatim", "--output-format", "streaming-json",
        "--cwd", str(d), "--max-turns", "1", "--tools", "", "--no-subagents", "--no-plan",
        "--disable-web-search", "--no-auto-update",
        "--deny", "Bash", "--deny", "Edit", "--deny", "Write", "--deny", "Read", "--deny", "Grep",
        "--deny", "WebFetch", "--deny", "MCPTool"]


def test_no_model_means_grok_auto_and_a_set_model_is_passed(fake):
    assert BackendConfig(kind="grok_cli").model == "auto"
    fake(OK).complete("P", "t")
    assert "-m" not in fake.call()["argv"] and "--effort" not in fake.call()["argv"]
    fake(OK, model="grok-4.6", effort="low").complete("P", "t")
    argv = fake.call(2)["argv"]
    assert argv[argv.index("-m") + 1] == "grok-4.6" and argv[argv.index("--effort") + 1] == "low"


def test_the_prompt_file_holds_the_prefix_then_the_tail(fake):
    fake(OK).complete("PREFIX", "the tail")
    body = fake.call()["files"]["prompt.md"]
    assert body.index("PREFIX") < body.index("the tail")
    assert "read_file" not in body


def test_harness_tools_and_a_schema_are_described_in_the_prompt(fake):
    tools = [{"name": "read_file", "description": "read a file", "input_schema": {"type": "object"}}]
    fake(OK).complete("P", "t", tools=tools, schema={"type": "object", "required": ["answer"]})
    body = fake.call()["files"]["prompt.md"]
    assert "read_file" in body and "read a file" in body and '"kind": "action"' in body
    assert '"required": ["answer"]' in body


def test_text_streams_and_usage_and_cost_are_recorded(fake):
    got = []
    r = fake(OK).complete("P", "t", on_chunk=got.append)
    assert got == ["hel", "lo"] and r.text == "hello"
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens,
            r.usage.cache_write_tokens) == (10, 5, 900, 40)
    assert r.raw["billing"] == "plan" and r.raw["list_price_usd"] == 0.0042 and r.raw["model"] == "grok-4.6"
    assert r.raw["stop_reason"] == "end_turn"


def test_usage_lines_add_up_when_end_has_no_usage(fake):
    u = {"type": "usage", "usage": USAGE}
    r = fake([text("x"), u, u, {"type": "end", "stopReason": "end_turn"}]).complete("P", "t")
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens) == (20, 10, 1800)


def test_a_json_action_in_the_text_is_passed_through(fake):
    action = json.dumps({"kind": "action", "tool": "read_file", "args": {"path": "a.txt"}})
    assert fake([text(action), end()]).complete("P", "t").text == action


def test_unknown_event_types_are_ignored(fake):
    r = fake([{"type": "plan", "entries": []}, {"type": "auto_compact_start"},
              {"type": "tool_call", "toolCallId": "c", "toolName": "read_file"}, text("ok"), end()]).complete("P", "t")
    assert r.text == "ok"


def test_the_api_key_and_secrets_never_reach_the_child(fake, monkeypatch):
    for k in ("XAI_API_KEY", "XAI_MANAGEMENT_KEY", "GROK_CLI_CHAT_PROXY_BASE_URL", "GROK_CONFIG",
              "GROK_CONFIG_PATH", "STORED_SECRET", "OPENAI_API_KEY"):
        monkeypatch.setenv(k, "s3cret")
    keystore.put("STORED_SECRET", "s3cret")
    config_from_raw({"autonomy": {"auto_review": False}, "backends": {"grok": {"kind": "grok_cli"}}})
    fake(OK).complete("P", "t")
    env = fake.call()["env"]
    assert not [k for k in env if k.upper().startswith("XAI_")]
    assert not {"GROK_CLI_CHAT_PROXY_BASE_URL", "GROK_CONFIG", "GROK_CONFIG_PATH", "STORED_SECRET",
                "OPENAI_API_KEY"} & set(env)
    assert "s3cret" not in json.dumps(env)


def test_the_child_is_locked_down_and_quiet(fake):
    fake(OK).complete("P", "t")
    env = fake.call()["env"]
    for k, v in grok_cli.ALWAYS.items():
        assert env[k] == v, k
    for k in ("GROK_DISABLE_AUTOUPDATER", "GROK_MEMORY", "GROK_SUBAGENTS", "GROK_WEB_FETCH",
              "GROK_CLAUDE_MCPS_ENABLED", "GROK_CLAUDE_RULES_ENABLED", "GROK_CURSOR_MCPS_ENABLED",
              "GROK_TELEMETRY_ENABLED", "GROK_TELEMETRY_TRACE_UPLOAD", "GROK_FEEDBACK_ENABLED"):
        assert k in env, k
    assert env["GROK_DISABLE_AUTOUPDATER"] == "1" and env["GROK_MEMORY"] == "0"


def test_telemetry_can_be_turned_on_but_updates_stay_off(fake, tmp_path):
    fake(OK, grok_telemetry=True).complete("P", "t")
    env = fake.call()["env"]
    assert env["GROK_DISABLE_AUTOUPDATER"] == "1"
    assert not {"GROK_TELEMETRY_ENABLED", "GROK_TELEMETRY_TRACE_UPLOAD"} & set(env)


def test_grok_home_is_never_the_real_one_in_tests(fake, tmp_path):
    real = str(sandbox.REAL_HOME / ".grok")
    assert os.environ["GROK_HOME"] != real and os.environ["GROK_HOME"].startswith(str(sandbox.HOME))
    fake(OK).complete("P", "t")
    assert fake.call()["env"]["GROK_HOME"] == os.environ["GROK_HOME"]
    fake(OK, grok_home=str(tmp_path / "gh")).complete("P", "t")
    assert fake.call(2)["env"]["GROK_HOME"] == str(tmp_path / "gh")


def test_no_file_under_grok_home_is_opened(fake, tmp_path, monkeypatch):
    home = tmp_path / "gh"
    home.mkdir()
    (home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(home))
    opened: list[str] = []

    def spy(real):
        def inner(f, *a, **k):
            if isinstance(f, (str, bytes, os.PathLike)):
                opened.append(os.path.abspath(os.fsdecode(f)))
            return real(f, *a, **k)
        return inner
    monkeypatch.setattr(builtins, "open", spy(builtins.open))
    monkeypatch.setattr(io, "open", spy(io.open))
    monkeypatch.setattr(os, "open", spy(os.open))
    for name in ("read_text", "read_bytes", "open"):
        monkeypatch.setattr(Path, name, spy(getattr(Path, name)))
    b = fake(OK)
    b.complete("P", "t")
    b.login()
    assert opened, "the spy saw nothing; it is not watching"
    banned = [str(Path.home() / ".grok"), str(home)]
    assert not [p for p in opened if any(p == x or p.startswith(x + os.sep) for x in banned)]


@pytest.mark.parametrize("msg", ["You have reached your usage limit for this week",
                                 "Rate limit exceeded (429 Too Many Requests)",
                                 "SuperGrok weekly quota exhausted"])
def test_a_limit_error_is_a_plan_limit_and_is_not_retried(fake, msg):
    with pytest.raises(PlanLimit) as e:
        fake([text("x"), error(msg), {"fake": "exit", "code": 1}]).complete("P", "t")
    assert msg in str(e.value) and e.value.backend == "grok"
    assert fake.calls() == 1


@pytest.mark.parametrize("msg", ["Authentication failed", "Not logged in", "401 Unauthorized: token expired"])
def test_an_auth_error_says_to_run_grok_login(fake, msg):
    with pytest.raises(NotLoggedIn, match="grok login"):
        fake([error(msg), {"fake": "exit", "code": 1}]).complete("P", "t")


def test_another_error_is_a_plain_backend_error(fake):
    with pytest.raises(BackendError, match="Couldn't start session") as e:
        fake([error("Couldn't start session: disk full"), {"fake": "exit", "code": 1}]).complete("P", "t")
    assert not isinstance(e.value, (PlanLimit, NotLoggedIn))
    assert fake.calls() == 1


def test_a_nonzero_exit_without_an_end_is_an_error_with_stderr(fake):
    with pytest.raises(BackendError, match="exit 1.*boom"):
        fake([text("x"), {"fake": "stderr", "text": "boom"}, {"fake": "exit", "code": 1}]).complete("P", "t")


def test_no_end_is_an_error_not_an_empty_answer(fake):
    with pytest.raises(BackendError, match="without an end"):
        fake([text("hi")]).complete("P", "t")


@pytest.mark.parametrize("line", ["not json at all", "[1, 2]"])
def test_a_malformed_line_raises(fake, line):
    with pytest.raises(BackendError, match="not a JSON object"):
        fake([{"fake": "raw", "text": line}, end()]).complete("P", "t")


def test_a_refusal_is_an_error(fake):
    with pytest.raises(BackendError, match="declined"):
        fake([end(stopReason="refusal")]).complete("P", "t")


@pytest.mark.parametrize("script", [OK, [error("usage limit reached"), {"fake": "exit", "code": 1}]])
def test_the_temp_folder_is_gone_after_success_and_error(fake, script):
    try:
        fake(script).complete("P", "t")
    except BackendError:
        pass
    assert not Path(fake.call()["cwd"]).exists()


def test_silence_past_the_read_idle_timeout_is_a_model_stall(fake):
    with pytest.raises(stall.ModelStall):
        fake([{"fake": "sleep", "s": 30}, end()], read_idle_s=1.0).complete("P", "t")


def test_a_missing_grok_says_how_to_install_and_sign_in(tmp_path):
    cfg = BackendConfig(kind="grok_cli", command=str(tmp_path / "nope"))
    with pytest.raises(BackendError, match="grok login"):
        GrokCliBackend("grok", cfg).complete("P", "t")


def test_no_command_never_searches_path_or_home_when_fallback_is_off(tmp_path, monkeypatch):
    real = tmp_path / ".grok" / "bin" / "grok.exe"
    real.parent.mkdir(parents=True)
    real.write_text("", encoding="utf-8")
    monkeypatch.setattr(grok_cli.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(grok_cli.shutil, "which", lambda _: None)
    monkeypatch.setenv("BUCEPHALUS_NO_CLI_FALLBACK", "1")
    cfg = BackendConfig(kind="grok_cli")
    with pytest.raises(BackendError, match="install"):
        grok_cli.find_grok(cfg)
    monkeypatch.delenv("BUCEPHALUS_NO_CLI_FALLBACK")
    assert grok_cli.find_grok(cfg) == [str(real)]


def test_the_registry_builds_a_grok_backend_billed_to_the_plan():
    cfg = config_from_raw({"autonomy": {"auto_review": False}, "backends": {
        "grok": {"kind": "grok_cli", "billing": "api"}}})
    b = build_backends(cfg)["grok"]
    assert isinstance(b, GrokCliBackend) and b.account == "Grok" and b.login_command == "grok login"
    assert b.cfg.billing == "plan" and b.cfg.model == "auto"


def test_status_claims_no_sign_in_state_it_cannot_check():
    assert GrokCliBackend("grok", BackendConfig(kind="grok_cli")).login() is None


def test_cli_settings_stay_with_their_kind():
    with pytest.raises(ValueError, match="grok_cli"):
        BackendConfig(kind="claude_cli", model="opus", grok_cli={"grok_home": "x"})
    with pytest.raises(ValueError, match="claude_cli"):
        BackendConfig(kind="grok_cli", claude_cli={"config_dir": "x"})
    b = BackendConfig(kind="grok_cli", grok_home="h", read_idle_s=5)
    assert b.grok_cli.grok_home == "h" and b.grok_cli.read_idle_s == 5 and b.claude_cli is None


def test_a_grok_backend_always_counts_as_remote_even_marked_local():
    from agent.profiles import reaches_a_remote_provider

    assert reaches_a_remote_provider(BackendConfig(kind="grok_cli", trust_tier="local"))


def test_a_real_grok_program_is_blocked_in_tests():
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        subprocess.run(["grok", "--version"], capture_output=True, timeout=5)
    assert got and "grok" in got[0]


def test_grok_and_xai_settings_are_sealed_secrets():
    for name in ("XAI_API_KEY", "GROK_AUTH_PROVIDER_COMMAND", "GROK_OIDC_CLIENT_ID", "GROK_CLI_CHAT_PROXY_BASE_URL"):
        assert sandbox.secret(name), name


def test_the_backend_reaches_grok_only_through_the_program():
    tree = ast.parse((SRC / "models" / "grok_cli.py").read_text(encoding="utf-8"))
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and not n.level}
    assert not mods & {"httpx", "requests", "urllib", "urllib3", "http", "socket", "aiohttp", "websockets"}, mods
    assert "auth.json" not in (SRC / "models" / "grok_cli.py").read_text(encoding="utf-8")


def test_a_fake_backend_call_reaches_no_network(fake):
    fake(OK).complete("P", "t")
    assert not sandbox.drain()


@pytest.mark.parametrize("msg", ["Context length limit exceeded", "context window limit reached: 300000 tokens",
                                 "Input tokens limit exceeded", "The prompt is too long: limit exceeded"])
def test_a_prompt_that_is_too_long_is_not_a_spent_plan(fake, msg):
    with pytest.raises(BackendError, match="too long") as e:
        fake([error(msg)]).complete("P", "t")
    assert not isinstance(e.value, PlanLimit)
