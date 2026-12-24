from __future__ import annotations

import ast
import asyncio
import json
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.config import BackendConfig, config_from_raw
from agent.models import copilot
from agent.models.base import BackendError, NotLoggedIn, PlanLimit
from agent.models.copilot import CopilotBackend
from agent.models.registry import build_backends

import sandbox

SRC = Path(__file__).resolve().parents[1] / "src" / "agent"


def ev(kind, **data):
    return SimpleNamespace(type=SimpleNamespace(value=kind), data=SimpleNamespace(**data))


def usage(**kw):
    return ev("assistant.usage", **{"model": "gpt-5", "input_tokens": 12, "output_tokens": 3, "cache_read_tokens": 100,
                                    "cache_write_tokens": 0, "cost": 1.0, **kw})


class FakeSession:
    def __init__(self, sdk):
        self.sdk = sdk
        self.handlers = []
        self.disconnected = False

    def on(self, handler):
        self.handlers.append(handler)
        return lambda: self.handlers.remove(handler)

    async def send_and_wait(self, prompt, timeout=60.0):
        self.sdk.prompts.append(prompt)
        self.sdk.timeouts.append(timeout)
        for step in self.sdk.script:
            if isinstance(step, tuple):
                name, args = step
                tool = next(t for t in self.sdk.session_kw["tools"]["definitions"] if t["name"] == name)
                await _maybe(tool["handler"](SimpleNamespace(tool_name=name, arguments=args, tool_call_id="c1")))
                continue
            for h in list(self.handlers):
                h(step)
            if step.type.value == "session.error":
                raise Exception(f"Session error: {step.data.message}")  # noqa: TRY002
        if self.sdk.send_error is not None:
            raise self.sdk.send_error
        return None

    async def disconnect(self):
        self.disconnected = True


async def _maybe(x):
    if hasattr(x, "__await__"):
        return await x
    return x


class FakeClient:
    def __init__(self, sdk):
        self.sdk = sdk
        self.stopped = False

    async def start(self):
        if self.sdk.start_error is not None:
            raise self.sdk.start_error

    async def create_session(self, **kw):
        self.sdk.session_kw = kw
        self.sdk.session = FakeSession(self.sdk)
        return self.sdk.session

    async def stop(self):
        self.stopped = True


class FakeSdk:
    def __init__(self, *script, start_error=None, send_error=None, quota=None):
        self.script = list(script)
        self.start_error = start_error
        self.send_error = send_error
        self.quota_result = quota
        self.prompts, self.timeouts, self.clients = [], [], []
        self.session_kw = None
        self.session = None

    def client(self, token, env, working_directory):
        c = FakeClient(self)
        c.token, c.env, c.working_directory = token, env, working_directory
        self.clients.append(c)
        return c

    def tool(self, name, description, parameters, handler):
        return {"name": name, "description": description, "parameters": parameters, "handler": handler}

    def deny(self):
        return lambda request, invocation: "denied"

    async def quota(self, client):
        await client.start()
        if isinstance(self.quota_result, Exception):
            raise self.quota_result
        return self.quota_result


def backend(sdk, **kw):
    return CopilotBackend("cloud", BackendConfig(kind="copilot", model="gpt-5", **kw), sdk=sdk)


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    for k in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def test_a_streamed_reply_maps_to_the_normal_backend_stream():
    sdk = FakeSdk(ev("assistant.message_delta", delta_content="hel"), ev("assistant.message_delta", delta_content="lo"),
                  ev("assistant.message", content="hello"), usage(), ev("session.idle", aborted=False))
    chunks = []
    r = backend(sdk).complete("SYSTEM", "say hello", on_chunk=chunks.append)
    assert chunks == ["hel", "lo"] and r.text == "hello" and r.backend == "cloud"
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens) == (12, 3, 100)
    assert r.raw["billing"] == "plan" and r.raw["premium_requests"] == 1.0 and r.raw["model"] == "gpt-5"
    assert sdk.prompts == ["say hello"]
    kw = sdk.session_kw
    assert kw["model"] == "gpt-5" and kw["system_message"] == {"mode": "replace", "content": "SYSTEM"}
    assert kw["events"] == {"streaming": True} and kw["tools"]["available_tools"] == []
    assert kw["permissions"]["on_request"](object(), {}) == "denied"
    assert sdk.session.disconnected and sdk.clients[0].stopped


def test_without_deltas_the_final_message_is_the_text():
    r = backend(FakeSdk(ev("assistant.message", content="whole"), usage(cost=0.0))).complete("s", "t")
    assert r.text == "whole" and r.raw["premium_requests"] == 0.0


def test_usage_adds_up_over_several_model_calls_in_one_turn():
    r = backend(FakeSdk(usage(), usage(input_tokens=1, output_tokens=1, cost=0.5),
                        ev("assistant.message", content="x"))).complete("s", "t")
    assert (r.usage.input_tokens, r.usage.output_tokens, r.raw["premium_requests"]) == (13, 4, 1.5)


def test_a_harness_tool_call_becomes_an_action():
    tools = [{"name": "read_file", "description": "read", "input_schema": {"type": "object"}}]
    sdk = FakeSdk(("read_file", {"path": "a.py"}), usage())
    r = backend(sdk).complete("s", "t", tools=tools)
    assert json.loads(r.text) == {"kind": "action", "tool": "read_file", "args": {"path": "a.py"}}
    assert r.raw["stop_reason"] == "tool_use"
    defs = sdk.session_kw["tools"]
    assert defs["available_tools"] == ["read_file"]
    assert defs["definitions"][0]["parameters"] == {"type": "object"}


def test_the_signed_in_user_is_the_default_and_the_runtime_gets_no_stray_token(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_x")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_y")
    sdk = FakeSdk(ev("assistant.message", content="ok"))
    backend(sdk).complete("s", "t")
    c = sdk.clients[0]
    assert c.token is None
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN"} & {k.upper() for k in c.env}


@pytest.mark.parametrize("token", ["gho_abc", "ghu_abc", "github_pat_abc"])
def test_an_accepted_token_type_is_passed_to_the_sdk(monkeypatch, token):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", token)
    sdk = FakeSdk(ev("assistant.message", content="ok"))
    backend(sdk).complete("s", "t")
    assert sdk.clients[0].token == token and "COPILOT_GITHUB_TOKEN" not in sdk.clients[0].env


@pytest.mark.parametrize("token", ["ghp_classic", "ghs_install", "nonsense"])
def test_a_wrong_token_type_gives_a_setup_message_before_any_sdk_call(monkeypatch, token):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", token)
    sdk = FakeSdk()
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "github_pat_" in str(e.value) and "copilot login" in str(e.value) and token not in str(e.value)
    assert not sdk.clients


def test_not_signed_in_gives_a_setup_message():
    sdk = FakeSdk(ev("session.error", error_type="authentication", message="Not authenticated", status_code=401))
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "copilot login" in str(e.value) and "COPILOT_GITHUB_TOKEN" in str(e.value)


def test_not_signed_in_at_start_gives_a_setup_message():
    sdk = FakeSdk(start_error=RuntimeError("Client failed to start: no authentication information found"))
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "copilot login" in str(e.value)


def test_an_expired_sign_in_says_so():
    sdk = FakeSdk(ev("session.error", error_type="authentication", message="token expired", status_code=401))
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "expired" in str(e.value) and "copilot login" in str(e.value)


def test_a_rejected_classic_token_from_the_service_says_which_types_work():
    sdk = FakeSdk(ev("session.error", error_type="authentication",
                     message="Classic personal access tokens are not supported", status_code=401))
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "github_pat_" in str(e.value)


def test_an_account_without_copilot_says_so():
    sdk = FakeSdk(ev("session.error", error_type="authorization", message="no copilot access", status_code=403))
    with pytest.raises(NotLoggedIn) as e:
        backend(sdk).complete("s", "t")
    assert "Copilot" in str(e.value) and "subscription" in str(e.value)


@pytest.mark.parametrize("err", [
    ev("session.error", error_type="quota", message="You have exceeded your premium request allowance", status_code=402),
    ev("session.error", error_type="query", message="premium requests used up", status_code=None),
    ev("session.error", error_type="rate_limit", message="slow down", status_code=429),
    ev("session_limits_exhausted.requested", request_id="r1", max_ai_credits=10, used_ai_credits=10),
], ids=["quota", "premium-text", "rate-limit", "credits"])
def test_credit_or_premium_request_exhaustion_is_a_plan_limit(err):
    sdk = FakeSdk(ev("assistant.message_delta", delta_content="par"), err, ev("assistant.message", content="x"))
    with pytest.raises(PlanLimit) as e:
        backend(sdk).complete("s", "t")
    assert e.value.backend == "cloud" and "Copilot" in str(e.value)
    assert sdk.session.disconnected and sdk.clients[0].stopped


def test_another_session_error_is_a_backend_error():
    sdk = FakeSdk(ev("session.error", error_type="model", message="model not found", status_code=400))
    with pytest.raises(BackendError) as e:
        backend(sdk).complete("s", "t")
    assert type(e.value) is BackendError and "model not found" in str(e.value)


def test_a_timeout_is_a_stall_not_a_task_failure():
    from agent.models.stall import ModelStall

    with pytest.raises(ModelStall):
        backend(FakeSdk(send_error=TimeoutError("Timeout after 180s waiting for session.idle"))).complete("s", "t")


def test_a_missing_sdk_says_how_to_install_it(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_copilot(name, *a, **k):
        if name == "copilot" or name.startswith("copilot."):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_copilot)
    with pytest.raises(BackendError) as e:
        CopilotBackend("cloud", BackendConfig(kind="copilot", model="gpt-5")).complete("s", "t")
    assert "bucephalus[copilot]" in str(e.value) and "microsoft-copilot-sdk" in str(e.value)


def test_billing_is_plan_and_cannot_be_set():
    b = BackendConfig(kind="copilot", model="gpt-5")
    assert b.billing == "plan"
    cfg = config_from_raw({"autonomy": {"auto_review": False},
                          "backends": {"cloud": {"kind": "copilot", "model": "gpt-5", "billing": "api"}}})
    assert cfg.backends["cloud"].billing == "plan"


def test_the_registry_builds_a_copilot_backend():
    cfg = config_from_raw({"autonomy": {"auto_review": False}, "backends": {"cloud": {"kind": "copilot", "model": "gpt-5"}}})
    b = build_backends(cfg)["cloud"]
    assert isinstance(b, CopilotBackend) and b.login_command == "copilot login" and b.account == "GitHub Copilot"


def test_login_status_reads_the_quota_through_the_sdk():
    snap = SimpleNamespace(is_unlimited_entitlement=False, entitlement_requests=300, used_requests=12)
    s = backend(FakeSdk(quota=SimpleNamespace(quota_snapshots={"premium_interactions": snap}))).login()
    assert s == {"logged_in": True, "plan": "12/300 premium requests"}
    out = backend(FakeSdk(quota=RuntimeError("Not authenticated"))).login()
    assert out == {"logged_in": False, "plan": None}


def test_the_backend_talks_to_copilot_only_through_the_sdk():
    tree = ast.parse((SRC / "models" / "copilot.py").read_text(encoding="utf-8"))
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and not n.level}
    assert not mods & {"httpx", "requests", "urllib", "urllib3", "http", "socket", "aiohttp", "websockets"}, mods
    assert "copilot" in mods


def test_no_code_names_a_copilot_endpoint():
    hosts = re.compile(r"githubcopilot\.com|copilot-proxy|copilot_internal|api\.individual\.githubcopilot")
    hits = [str(p) for p in SRC.rglob("*.py") if hosts.search(p.read_text(encoding="utf-8"))]
    assert not hits


def test_a_real_copilot_program_is_blocked_in_tests():
    with sandbox.expect_blocked() as got, pytest.raises(sandbox.Blocked):
        subprocess.run(["copilot", "--version"], capture_output=True, timeout=5)
    assert got and "copilot" in got[0]


def test_a_fake_backend_call_reaches_no_network():
    backend(FakeSdk(ev("assistant.message", content="ok"))).complete("s", "t")
    assert not sandbox.drain()


def test_copilot_settings_are_sealed_secrets():
    for name in ("COPILOT_GITHUB_TOKEN", "GITHUB_COPILOT_API_TOKEN", "COPILOT_API_URL", "COPILOT_CLI_PATH"):
        assert sandbox.secret(name), name


def test_copilot_module_constants_name_the_setup():
    assert "copilot login" in copilot.LOGIN and "COPILOT_GITHUB_TOKEN" in copilot.LOGIN


def test_a_copilot_backend_always_counts_as_remote_even_marked_local():
    from agent.profiles import reaches_a_remote_provider

    assert reaches_a_remote_provider(BackendConfig(kind="copilot", model="gpt-5", trust_tier="local"))


def test_the_runtime_is_locked_down_like_claude_cli(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    monkeypatch.setenv("SOME_SECRET", "x")
    monkeypatch.setenv("COPILOT_CLI_PATH", "C:/elsewhere/copilot.exe")
    sdk = FakeSdk(ev("assistant.message", content="ok"))
    backend(sdk).complete("s", "t")
    kw, env = sdk.session_kw, sdk.clients[0].env
    assert kw["enable_config_discovery"] is False and not kw.get("mcp")
    wd = Path(kw["working_directory"])
    assert wd.name.startswith("bucephalus-copilot-") and not wd.exists()
    assert sdk.clients[0].working_directory == str(wd)
    assert not {"OPENAI_API_KEY", "SOME_SECRET", "COPILOT_CLI_PATH"} & {k.upper() for k in env}
    assert "PATH" in {k.upper() for k in env}


def test_with_no_harness_tools_no_tool_is_offered():
    sdk = FakeSdk(ev("assistant.message", content="ok"))
    backend(sdk).complete("s", "t")
    t = sdk.session_kw["tools"]
    assert t["available_tools"] == [] and t["definitions"] == []


@pytest.mark.parametrize("msg", ["context length exceeds your model quota", "Context window limit: not enough credits for tokens"])
def test_a_prompt_that_is_too_long_is_not_a_spent_plan(msg):
    with pytest.raises(BackendError, match="too long") as e:
        backend(FakeSdk(ev("session.error", error_type="query", message=msg, status_code=400))).complete("s", "t")
    assert not isinstance(e.value, PlanLimit)


class LikeTheLibrary(FakeSession):
    """What the library does: the timeout covers the whole turn, and an error in a listener is logged, not raised."""

    async def send_and_wait(self, prompt, timeout=60.0):
        async def turn():
            for gap, step in self.sdk.script:
                await asyncio.sleep(gap)
                for h in list(self.handlers):
                    try:
                        h(step)
                    except Exception:  # noqa: BLE001
                        pass

        await asyncio.wait_for(turn(), timeout)


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setitem(globals(), "FakeSession", LikeTheLibrary)
    monkeypatch.setattr(copilot, "IDLE_S", 1.0)


def test_a_long_turn_that_keeps_talking_is_not_a_stall(library):
    steps = [(0.2, ev("assistant.reasoning_delta", delta_content="hm"))] * 8
    assert backend(FakeSdk(*steps, (0, ev("assistant.message", content="done")))).complete("s", "t").text == "done"


def test_silence_is_a_stall(library):
    from agent.models.stall import ModelStall

    t0 = time.monotonic()
    with pytest.raises(ModelStall):
        backend(FakeSdk((0, usage()), (30, ev("assistant.message", content="late")))).complete("s", "t")
    assert time.monotonic() - t0 < 15


def test_a_stall_seen_in_the_listener_reaches_the_run(library, monkeypatch):
    from agent.models import stall

    class Clock:
        t = 1000.0

        def time(self):
            Clock.t += 10.0
            return Clock.t

    stall.reset_rates()
    for _ in range(3):
        stall.record_rate("copilot|gpt-5", 10.0)
    monkeypatch.setattr(stall, "time", Clock())
    slow = [(0, ev("assistant.message_delta", delta_content="x"))] * 40
    try:
        with pytest.raises(stall.ModelStall):
            backend(FakeSdk(*slow, (0, ev("assistant.message", content="x")))).complete("s", "t")
    finally:
        stall.reset_rates()


def test_an_error_from_the_reader_of_the_answer_stops_the_turn(library):
    class Cancelled(Exception):
        pass

    def cancel(_):
        raise Cancelled

    with pytest.raises(Cancelled):
        backend(FakeSdk((0, ev("assistant.message_delta", delta_content="x")),
                        (0, ev("assistant.message", content="x")))).complete("s", "t", on_chunk=cancel)
