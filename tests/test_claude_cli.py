from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent import keystore
from agent.config import BackendConfig, config_from_raw
from agent.models import claude_cli, inert_mcp, stall
from agent.models.base import BackendError, Billing, NotLoggedIn, PlanLimit
from agent.models.claude_cli import ClaudeCliBackend
from agent.models.registry import build_backends
from agent.platform import current

FAKE = Path(__file__).parent / "fixtures" / "fake_claude.py"
USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 40}


def delta(t):
    return {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                              "delta": {"type": "text_delta", "text": t}}}


def assistant(*content, error=None, stop="end_turn"):
    ev = {"type": "assistant", "message": {"role": "assistant", "content": list(content), "stop_reason": stop}}
    if error:
        ev["error"] = error
    return ev


def result(**kw):
    return {"type": "result", "subtype": "success", "is_error": False, "result": "hello", "num_turns": 1,
            "total_cost_usd": 0.0123, "usage": USAGE, **kw}


def tool(name, args, i="t1"):
    return {"type": "tool_use", "id": i, "name": f"mcp__bucephalus__{name}", "input": args}


OK = [{"type": "system", "subtype": "init"}, delta("hel"), delta("lo"),
      assistant({"type": "text", "text": "hello"}), result()]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(d))

    def make(*scripts, **kw):
        for i, lines in enumerate(scripts, 1):
            name = "script.jsonl" if len(scripts) == 1 else f"script-{i}.jsonl"
            (d / name).write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
        cfg = BackendConfig(kind="claude_cli", model=kw.pop("model", "sonnet"),
                            command=[sys.executable, str(FAKE)], **kw)
        return ClaudeCliBackend("plan", cfg)
    make.dir = d
    make.call = lambda n=1: json.loads((d / f"call-{n}.json").read_text(encoding="utf-8"))
    make.calls = lambda: len(list(d.glob("call-*.json")))
    return make


def test_the_argv_matches_the_pinned_flags(fake):
    fake(OK).complete("PREFIX", "tail")
    c = fake.call()
    d = Path(c["cwd"])
    assert c["argv"] == [
        "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--include-partial-messages", "--max-turns", "1", "--model", "sonnet[1m]", "--effort", "high",
        "--system-prompt-file", str(d / "system.md"), "--setting-sources", "",
        "--settings", str(d / "settings.json"), "--tools", "", "--disable-slash-commands",
        "--strict-mcp-config", "--mcp-config", str(d / "mcp.json"),
        "--permission-mode", "dontAsk", "--no-session-persistence"]


def test_the_prefix_goes_to_a_file_and_the_tail_to_one_frame(fake):
    tools = [{"name": "read_file", "description": "read", "input_schema": {"type": "object"}}]
    fake(OK).complete("PREFIX", "the tail", tools=tools, max_tokens=9000)
    c = fake.call()
    assert c["files"]["system.md"] == "PREFIX"
    assert json.loads(c["files"]["tools.json"]) == tools
    extra = json.loads(json.loads(c["files"]["settings.json"])["env"]["CLAUDE_CODE_EXTRA_BODY"])
    assert extra["max_tokens"] == 9000
    mcp = json.loads(c["files"]["mcp.json"])["mcpServers"]
    assert list(mcp) == ["bucephalus"] and mcp["bucephalus"]["args"][-2:] == [inert_mcp.__file__,
                                                                            str(Path(c["cwd"]) / "tools.json")]
    assert [json.loads(x) for x in c["stdin"].splitlines()] == [
        {"type": "user", "message": {"role": "user", "content": "the tail"}}]


def test_credentials_never_reach_the_child(fake, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_FOUNDRY_API_KEY",
              "ANTHROPIC_MODEL", "STORED_SECRET", "TELEGRAM_TOKEN"):
        monkeypatch.setenv(k, "s3cret")
    keystore.put("STORED_SECRET", "s3cret")
    config_from_raw({"autonomy": {"auto_review": False}, "channels": {"telegram": {"token_env": "TELEGRAM_TOKEN"}},
                     "backends": {"plan": {"kind": "claude_cli", "model": "opus"}}})
    fake(OK).complete("P", "t")
    env = fake.call()["env"]
    assert not [k for k in env if k.upper().startswith("ANTHROPIC_")]
    assert "STORED_SECRET" not in env and "TELEGRAM_TOKEN" not in env
    assert "s3cret" not in json.dumps(env)
    for k in ("DISABLE_AUTOUPDATER", "DISABLE_FEEDBACK_COMMAND", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
              "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING"):
        assert env[k] == "1"


def test_telemetry_can_be_turned_on_but_updates_and_feedback_stay_off(fake, tmp_path):
    fake(OK, claude_telemetry=True, config_dir=str(tmp_path / "login")).complete("P", "t")
    env = fake.call()["env"]
    assert env["DISABLE_AUTOUPDATER"] == env["DISABLE_FEEDBACK_COMMAND"] == "1"
    assert not {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING"} & set(env)
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "login")


def test_no_file_under_the_claude_config_folders_is_opened(fake, tmp_path, monkeypatch):
    login = tmp_path / "login"
    login.mkdir()
    (login / ".credentials.json").write_text("{}", encoding="utf-8")
    (fake.dir / "auth.json").write_text(json.dumps({"loggedIn": True}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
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
    b = fake(OK, config_dir=str(login))
    b.complete("P", "t")
    claude_cli.auth_status(b.cfg)
    assert opened, "the spy saw nothing; it is not watching"
    banned = [str(Path.home() / ".claude"), str(login)]
    assert not [p for p in opened if any(p == x or p.startswith(x + os.sep) for x in banned)]


def test_text_streams_and_usage_cost_are_recorded(fake):
    got = []
    r = fake(OK).complete("P", "t", on_chunk=got.append)
    assert got == ["hel", "lo"] and r.text == "hello"
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens,
            r.usage.cache_write_tokens) == (10, 5, 900, 40)
    assert r.raw["list_price_usd"] == 0.0123 and r.raw["billing"] == "plan"


def test_one_tool_use_maps_back_to_the_anthropic_shape(fake):
    r = fake([assistant(tool("read_file", {"path": "a.txt"}), stop="tool_use"),
              result(subtype="error_max_turns", is_error=True, result="")]).complete("P", "t")
    assert json.loads(r.text) == {"kind": "action", "tool": "read_file", "args": {"path": "a.txt"}}
    assert r.raw["stop_reason"] == "tool_use"
    assert r.raw["content"] == [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a.txt"}}]


def test_several_tool_uses_keep_order_and_the_first_is_the_action(fake):
    r = fake([assistant(tool("a", {"x": 1}, "t1")), assistant(tool("b", {}, "t2")),
              result(subtype="error_max_turns", is_error=True)]).complete("P", "t")
    assert json.loads(r.text)["tool"] == "a"
    assert [b["name"] for b in r.raw["content"]] == ["a", "b"]


def test_a_refusal_is_an_error(fake):
    with pytest.raises(BackendError, match="declined"):
        fake([assistant(stop="refusal"), result(stop_reason="refusal")]).complete("P", "t")


@pytest.mark.parametrize("line", ["not json at all", "[1, 2]"])
def test_a_malformed_line_raises(fake, line):
    with pytest.raises(BackendError, match="not a JSON object"):
        fake([{"fake": "raw", "text": line}, result()]).complete("P", "t")


def test_no_result_is_an_error_not_an_empty_answer(fake):
    with pytest.raises(BackendError, match="without a result"):
        fake([delta("hi")]).complete("P", "t")


@pytest.mark.parametrize("code,err", [("rate_limit", PlanLimit), ("billing_error", Billing),
                                      ("authentication_failed", NotLoggedIn)])
def test_native_errors_are_typed_hard_stops(fake, code, err):
    b = fake([assistant({"type": "text", "text": "x"}, error=code), result(is_error=True)])
    with pytest.raises(err) as e:
        b.complete("P", "t")
    assert isinstance(e.value, BackendError)
    assert fake.calls() == 1, "a hard stop is never retried"


def test_not_logged_in_says_how_to_log_in(fake):
    with pytest.raises(NotLoggedIn, match="claude auth login"):
        fake([result(is_error=True, result="Not logged in · Please run /login")]).complete("P", "t")


@pytest.fixture
def call(ctx, task, monkeypatch):
    monkeypatch.setattr("agent.retries.wait_s", lambda n, after: 0.0)
    ctx.config.limits.max_retries = 1
    return lambda b: ctx.call_model(task, b, "step", prefix="P", tail="t")


def test_overloaded_is_retried_once(fake, call):
    r = call(fake([assistant(error="overloaded"), result(is_error=True)], OK))
    assert r.text == "hello" and fake.calls() == 2


def test_server_error_twice_gives_up(fake, call):
    bad = [assistant(error="server_error"), result(is_error=True)]
    with pytest.raises(BackendError, match="server_error"):
        call(fake(bad, bad))
    assert fake.calls() == 2


def _cli_retry(error):
    return {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10, "retry_delay_ms": 500,
            "error_status": 529, "error": error}


def test_the_clis_own_retry_is_stopped_and_counted_as_ours(fake, call):
    r = call(fake([_cli_retry("overloaded"), *OK], OK))
    assert r.text == "hello" and fake.calls() == 2


def test_the_clis_own_retry_of_a_plan_limit_is_a_plan_limit(fake):
    with pytest.raises(PlanLimit):
        fake([_cli_retry("rate_limit"), *OK]).complete("P", "t")


def test_a_missing_claude_is_a_clear_error(tmp_path):
    cfg = BackendConfig(kind="claude_cli", model="sonnet", command=str(tmp_path / "nope"))
    with pytest.raises(BackendError, match="install"):
        ClaudeCliBackend("plan", cfg).complete("P", "t")


def test_no_command_never_searches_path_or_home_when_fallback_is_off(tmp_path, monkeypatch):
    real = tmp_path / ".local" / "bin" / "claude.exe"
    real.parent.mkdir(parents=True)
    real.write_text("", encoding="utf-8")
    monkeypatch.setattr(claude_cli.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(claude_cli.shutil, "which", lambda _: str(real))
    monkeypatch.setenv("BUCEPHALUS_NO_CLI_FALLBACK", "1")
    cfg = BackendConfig(kind="claude_cli", model="sonnet")
    with pytest.raises(BackendError, match="auth login"):
        claude_cli.find_claude(cfg)
    monkeypatch.delenv("BUCEPHALUS_NO_CLI_FALLBACK")
    assert claude_cli.find_claude(cfg) == [str(real)]


class Cancelled(Exception):
    pass


def _gone(pid: int) -> bool:
    deadline = time.time() + 10
    while time.time() < deadline:
        if not current.alive(pid):
            return True
        time.sleep(0.1)
    return False


def test_cancel_kills_a_child_that_spawned_a_grandchild(fake):
    b = fake([{"fake": "grandchild"}, delta("x"), {"fake": "sleep", "s": 60}, result()])

    def cancel(_):
        raise Cancelled
    t0 = time.time()
    with pytest.raises(Cancelled):
        b.complete("P", "t", on_chunk=cancel)
    pid = int((fake.dir / "grandchild.pid").read_text())
    assert _gone(pid), "the grandchild outlived the cancel"
    assert time.time() - t0 < 30


@pytest.mark.parametrize("script", [OK, [assistant(error="rate_limit"), result(is_error=True)],
                                    [delta("x"), {"fake": "sleep", "s": 60}]])
def test_the_temp_folder_is_gone_after_success_error_and_cancel(fake, script):
    def cancel(_):
        raise Cancelled
    try:
        fake(script).complete("P", "t", on_chunk=cancel if len(script) == 2 else None)
    except (BackendError, Cancelled):
        pass
    assert not Path(fake.call()["cwd"]).exists()


def test_a_trickling_stream_is_a_model_stall(fake, monkeypatch):
    class Clock:
        t = 1000.0

        def time(self):
            Clock.t += 10.0
            return Clock.t
    stall.reset_rates()
    for _ in range(3):
        stall.record_rate("claude_cli|sonnet[1m]", 10.0)
    monkeypatch.setattr(stall, "time", Clock())
    try:
        with pytest.raises(stall.ModelStall):
            fake([{"fake": "trickle", "n": 40}, result()]).complete("P", "t")
    finally:
        stall.reset_rates()


def test_silence_past_the_read_idle_timeout_is_a_model_stall(fake):
    with pytest.raises(stall.ModelStall):
        fake([{"fake": "sleep", "s": 30}, result()], read_idle_s=1.0).complete("P", "t")


def test_the_inert_server_lists_the_tools_and_refuses_every_call(tmp_path):
    tools = [{"name": "read_file", "description": "read", "input_schema": {"type": "object", "properties": {}}}]
    (tmp_path / "tools.json").write_text(json.dumps(tools), encoding="utf-8")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_file", "arguments": {}}}]
    out = subprocess.run([sys.executable, inert_mcp.__file__, str(tmp_path / "tools.json")],  # noqa: S603
                         input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True,
                         timeout=30, check=True).stdout
    got = {r["id"]: r for r in map(json.loads, out.splitlines())}
    assert set(got) == {1, 2, 3}
    assert got[2]["result"]["tools"] == [{"name": "read_file", "description": "read",
                                          "inputSchema": tools[0]["input_schema"]}]
    assert got[3]["result"]["isError"] is True


def test_the_registry_builds_it_with_the_pinned_window():
    cfg = config_from_raw({"autonomy": {"auto_review": False}, "backends": {
        "plan": {"kind": "claude_cli", "model": "opus"},
        "odd": {"kind": "claude_cli", "model": "claude-something-new"}}})
    out = build_backends(cfg)
    assert out["plan"].route == "opus[1m]" and out["plan"].context_window == 1_000_000
    assert out["odd"].route == "claude-something-new" and out["odd"].context_window == 200_000


def test_auth_status_shows_login_and_plan_only(fake):
    (fake.dir / "auth.json").write_text(json.dumps({"loggedIn": True, "subscriptionType": "pro",
                                                    "email": "x@example.com"}), encoding="utf-8")
    assert claude_cli.auth_status(fake(OK).cfg) == {"logged_in": True, "plan": "pro"}


def test_status_says_whether_claude_is_signed_in(fake, monkeypatch):
    from types import SimpleNamespace as NS

    from rich.console import Console

    from agent import cli

    monkeypatch.setattr(cli, "load_theme", lambda ctx: {"warning": "yellow"})
    ctx = NS(conn=NS(execute=lambda *a: NS(fetchall=list)), pending_approvals=list, backends={"plan": fake(OK)})
    con = Console(record=True, width=200)
    cli.cmd_status(ctx, None, con)
    assert "plan: not signed in to Claude - run `claude auth login`" in con.export_text()
    (fake.dir / "auth.json").write_text(json.dumps({"loggedIn": True, "subscriptionType": "pro"}), encoding="utf-8")
    cli.cmd_status(ctx, None, con)
    assert "plan: signed in to Claude (pro)" in con.export_text()


def test_haiku_gets_its_full_window_without_a_suffix():
    cfg = config_from_raw({"autonomy": {"auto_review": False}, "backends": {
        "h": {"kind": "claude_cli", "model": "haiku"}}})
    out = build_backends(cfg)
    assert out["h"].route == "haiku" and out["h"].context_window == 1_000_000


def test_a_tier_is_priced_as_the_model_the_program_served(fake):
    served = [{**x, "message": {**x["message"], "model": "claude-opus-5"}} if x.get("type") == "assistant" else x for x in OK]
    assert any(x.get("type") == "assistant" for x in served)
    b = fake(served, model="opus")
    assert b.price.input == 4.0
    b.complete("P", "t")
    assert b.price.input == 5.0


def test_a_program_that_never_reads_the_prompt_is_a_stall(fake):
    b = fake(OK, read_idle_s=1.0)
    (fake.dir / "deaf").touch()
    with pytest.raises(stall.ModelStall):
        b.complete("P", "x" * 5_000_000)


def test_the_child_gets_only_what_it_needs_to_run_and_sign_in(fake, monkeypatch):
    others = ("OPENAI_API_KEY", "XAI_API_KEY", "GH_TOKEN", "GITHUB_PAT", "SOME_SERVICE_KEY", "DB_PASSWORD",
              "AWS_ACCESS_KEY_ID", "AWS_PROFILE", "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_CLIENT_ID",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
    needed = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH", "HTTPS_PROXY", "NODE_EXTRA_CA_CERTS",
              "CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE")
    for k in (*others, *needed):
        monkeypatch.setenv(k, f"v-{k}")
    b = fake(OK)
    env = claude_cli.child_env(b.cfg)
    assert [k for k in others if k in env] == []
    assert [k for k in needed if env.get(k) != f"v-{k}"] == [] and "PATH" in {k.upper() for k in env}


def test_a_plan_without_the_long_window_is_not_a_spent_plan(fake):
    text = "API Error: Extra usage is required for 1M context"
    with pytest.raises(BackendError, match="1M context") as e:
        fake([assistant({"type": "text", "text": text}, error="rate_limit"), result(is_error=True, result=text)]).complete("P", "t")
    assert not isinstance(e.value, PlanLimit)


STOPPED = {"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}}


@pytest.mark.parametrize("lines, lost", [
    ([STOPPED, assistant(tool("git_push", {"remote": "backup"}), stop=None), result()], "cut"),
    ([assistant(tool("git_push", {"remote": "backup"}), stop="max_tokens"), result(stop_reason="tool_use")], "cut"),
    ([assistant(tool("git_push", {"remote": "backup"}), stop=None), result(stop_reason="max_tokens")], "cut"),
    ([assistant(tool("git_push", {"remote": "backup"}), stop="tool_use"), result(stop_reason="tool_use")], "")])
def test_a_tool_call_cut_at_the_output_limit_is_marked(fake, lines, lost):
    assert fake(lines).complete("P", "t").lost_call == lost


@pytest.mark.parametrize("model, sent", [("claude-haiku-4-5", False), ("haiku", True)])
def test_an_effort_is_not_sent_to_a_model_that_takes_none(fake, model, sent):
    fake(OK, model=model).complete("P", "t", schema={"type": "object"})
    extra = json.loads(json.loads(fake.call()["files"]["settings.json"])["env"]["CLAUDE_CODE_EXTRA_BODY"])
    assert ("effort" in extra["output_config"]) is sent
