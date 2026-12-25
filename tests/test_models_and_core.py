from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from agent import runlock
from agent.assure import monitor, verifiers
from agent.config import BackendConfig, load_config, load_dotenv
from agent.execute.loop import run_task
from agent.kernel.types import ModelResponse, TaskContract, TokenUsage
from agent.models import stall, tiers
from agent.models.anthropic import AnthropicBackend
from agent.models.base import BackendError
from agent.models.ollama import OllamaBackend
from agent.models.openai_compat import OpenAICompatibleBackend
from agent.tokens import count_tokens
from fake_model_server import said, serving, sse
from test_anthropic_streaming import FakeMessages, FakeStream
from test_openai_compat import FakeClient
from test_openai_responses import ev

CHILD_ENV = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(runlock.__file__))}
TOOLS = [{"name": "write_file", "description": "write", "input_schema": {"type": "object"}}]
WHOLE = {"path": "work/new.txt", "content": "half"}


@pytest.fixture(autouse=True)
def _fresh():
    tiers.forget()
    stall.reset_rates()
    stall.reset_injection_counter()
    yield
    tiers.forget()
    stall.reset_rates()


# ---- E2: a tool call that did not arrive whole is never run

def claude(stop, args=WHOLE):
    msg = NS(content=[NS(type="text", text="I write it."), NS(type="tool_use", id="t", name="write_file", input=args)],
             stop_reason=stop, stop_details=None, model="claude-opus-5",
             usage=NS(input_tokens=9, output_tokens=9, cache_read_input_tokens=0, cache_creation_input_tokens=0))
    return AnthropicBackend("cloud", BackendConfig(kind="anthropic", model="claude-opus-5"),
                            client=NS(messages=FakeMessages(FakeStream([], msg))))


def openai(lines, **cfg):
    base = {"kind": "openai", "model": "m", "base_url": "http://127.0.0.1:9/v1", "input_cost_per_mtok": 0.0, **cfg}
    return OpenAICompatibleBackend("cloud", BackendConfig(**base), client=FakeClient(list(lines)))


def chat(finish, raw=json.dumps(WHOLE), **cfg):
    call = said(tool_calls=[{"index": 0, "function": {"name": "write_file", "arguments": raw}}])
    return openai(sse(call, said(finish=finish)), **cfg)


def responses(reason, raw=json.dumps(WHOLE)):
    item = {"type": "function_call", "id": "f", "call_id": "c", "name": "write_file", "arguments": raw}
    kind = "incomplete" if reason else "completed"
    return openai(ev({"type": "response.output_item.done", "item": item},
                     {"type": f"response.{kind}", "response": {"incomplete_details": reason and {"reason": reason}}}),
                  api_mode="responses")


LOST = {"claude": lambda: claude("max_tokens"), "claude, window full": lambda: claude("model_context_window_exceeded"),
        "chat": lambda: chat("length"), "chat, broken arguments": lambda: chat("tool_calls", '{"path": "work/new.t'),
        "responses": lambda: responses("max_output_tokens"),
        "responses, broken arguments": lambda: responses(None, '{"path": "work/new.t')}
KEPT = {"claude": lambda: claude("tool_use"), "chat": lambda: chat("tool_calls"), "responses": lambda: responses(None)}


@pytest.mark.parametrize("how", LOST)
def test_a_cut_tool_call_is_not_run_and_the_model_is_told(ctx, task, workspace, how):
    ctx.backends["cloud"] = b = LOST[how]()
    ctx.config.autonomy.approve_scoped_writes = True
    asked = []
    real = b.complete
    b.complete = lambda **kw: asked.append(kw["tail"]) or real(**kw)
    r = run_task(ctx, task.id)
    assert r.status == "stuck" and len(asked) <= 6, "every answer is cut: the task has to end"
    assert not (workspace / "new.txt").exists() and not ctx.log.has(task.id, "tool.receipt")
    assert "tool call to write_file" in asked[1] and "Nothing was written or run" in asked[1]
    assert ("smaller call" in asked[1]) is ("broken" not in how)


@pytest.mark.parametrize("how", KEPT)
def test_a_whole_tool_call_is_still_run(ctx, task, workspace, how):
    ctx.backends["cloud"] = KEPT[how]()
    ctx.config.autonomy.approve_scoped_writes = True
    ctx.config.limits.max_steps = 1
    run_task(ctx, task.id)
    assert (workspace / "new.txt").read_text() == "half"


def ollama(done_reason, text="", args=WHOLE, **cfg):
    message = {"content": text, "tool_calls": [{"function": {"name": "write_file", "arguments": args}}]}
    with serving(json.dumps({"message": message}), json.dumps({"done": True, "done_reason": done_reason})) as (url, _):
        b = OllamaBackend("cloud", BackendConfig(kind="ollama", model="m", endpoint=url, trust_tier="local",
                                                 tool_call_mode="native", **cfg))
        return b.complete("p", "t", tools=TOOLS)


def test_ollama_marks_a_call_that_did_not_arrive_whole():
    assert [ollama("stop").lost_call, ollama("length").lost_call, ollama("stop", args='{"pa').lost_call] == ["", "cut", "broken"]


def test_a_call_written_as_text_and_cut_is_named_as_cut(ctx, task):
    b = ctx.backends["cloud"]
    replies = iter(['<action tool="write_file">{"path": "work/new.txt", "content": "ha', '<final>{"answer": "ok'])
    tails = []

    def complete(**kw):
        tails.append(kw["tail"])
        text = next(replies, None)
        return ModelResponse(text=text or '<final>{"answer": "ok"}</final>', usage=TokenUsage(), backend="cloud", wall_ms=1,
                             raw={"stop_reason": "max_tokens" if text else "end_turn"})

    b.complete = complete
    assert run_task(ctx, task.id).status == "done"
    assert "smaller call" in tails[1]
    assert tails[2].count("smaller call") == 1 and "no <action>, <code>, or <final> block" in tails[2], "an answer is no call"


# ---- E5: with native tools the call wins over the sentence before it

def test_a_sentence_before_an_ollama_tool_call_does_not_end_the_task():
    r = ollama("stop", text="I will write the file first.")
    assert json.loads(r.text) == {"kind": "action", "tool": "write_file", "args": WHOLE}


# ---- E4: a paid server that reports no usage

LONG = "word " * 4000
PAID = {"input_cost_per_mtok": 10.0, "output_cost_per_mtok": 100.0}
ZERO = {"choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0}}


def last_call(ctx):
    return ctx.conn.execute("SELECT input_tokens, output_tokens, cost_usd, price_flag FROM calls ORDER BY id DESC LIMIT 1").fetchone()


@pytest.mark.parametrize("more", [(), (ZERO,)], ids=["nothing", "zeros"])
def test_a_paid_server_that_reports_no_usage_is_charged_the_estimate(ctx, task, more):
    b = openai(sse(said("one two three four five six"), said(finish="stop"), *more), **PAID)
    ctx.call_model(task, b, "step", prefix=LONG, tail="q")
    i, o, usd, flag = last_call(ctx)
    assert (i, o) == (count_tokens(LONG) + count_tokens("q"), count_tokens("one two three four five six"))
    assert usd == pytest.approx((i * 10 + o * 100) / 1e6) and flag == "tokens_estimated"


def test_reported_usage_is_taken_as_it_is(ctx, task):
    used = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    ctx.call_model(task, openai(sse(said("ok"), said(finish="stop"), used), **PAID), "step", prefix=LONG, tail="q")
    assert last_call(ctx) == (7, 3, pytest.approx(370 / 1e6), None)


@pytest.mark.parametrize("cfg", [{"trust_tier": "local"}, {"input_cost_per_mtok": 0.0}], ids=["local", "free"])
def test_a_free_or_local_server_without_usage_costs_nothing_and_warns_of_nothing(ctx, task, cfg):
    b = OpenAICompatibleBackend("cloud", BackendConfig(kind="openai", model="m", base_url="http://127.0.0.1:9/v1", **cfg),
                                client=FakeClient(sse(said("ok"), said(finish="stop"))))
    ctx.call_model(task, b, "step", prefix=LONG, tail="q")
    assert last_call(ctx)[2:] == (0.0, None) and not ctx.log.has(task.id, "budget.warning")


# ---- E3: schedules around both clock changes, with the floor that the scheduler uses

CLOCK = """
import json, sys
from datetime import datetime
from agent.schedule import Cron, GRACE_S
def runs(spec, start, hours):
    c, last, now, fired = Cron.parse(spec), start, start, []
    while now < start + hours * 3600:
        now += 30
        first = c.next_after(last)
        latest = c.last_at_or_before(now, first) if first <= now else None
        if latest is None:
            continue
        assert now - latest <= GRACE_S and c.last_at_or_before(latest - 60, first) is None, (spec, "one was missed")
        fired.append(round((latest - start) / 60))
        last = latest
    return fired
spring, autumn = datetime(2026, 3, 8).timestamp(), datetime(2026, 11, 1).timestamp()
assert datetime.fromtimestamp(spring + 7200).hour == 3 and datetime.fromtimestamp(autumn + 7200).hour == 1
print(json.dumps({s: [runs(s, spring, 28), runs(s, autumn, 28)] for s in sys.argv[1:]}))
"""
# minutes after midnight, over 28 real hours: in spring the clock goes from 2:00 to 3:00, in autumn from 2:00 to 1:00
CLOCKS = {
    "30 2 * * *": ([150, 1530], [210, 1650]), "0 2 * * *": ([120, 1500], [180, 1620]), "15,45 2 * * *": ([135, 165, 1515, 1545], [195, 225, 1635, 1665]),
    "30 1 * * *": ([90, 1470], [90, 1590]), "30 3 * * *": ([150, 1590], [270]),
    "30 2,3 * * *": ([150, 1530, 1590], [210, 270, 1650]),
    "0 * * * *": (list(range(60, 1681, 60)),) * 2, "*/20 * * * *": (list(range(20, 1681, 20)),) * 2,
    "0 */2 * * *": ([120, 180, *range(300, 1381, 120), 1500, 1620], [180, *range(300, 1501, 120), 1620]),
}


def test_every_schedule_runs_each_due_time_once_around_both_clock_changes():
    r = subprocess.run([sys.executable, "-c", CLOCK, *CLOCKS], capture_output=True, text=True, timeout=110,
                       env={**CHILD_ENV, "TZ": "EST5EDT" if os.name == "nt" else "EST5EDT,M3.2.0,M11.1.0"})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {k: list(v) for k, v in CLOCKS.items()}


# ---- E6, E7: what the pytest and ruff checks look at

SKIP = "import pytest\n\n@pytest.mark.skip(reason='needs a printer')\ndef test_a():\n    assert False\n"
GOOD = "def test_a():\n    assert True\n"
BAD = "def test_a():\n    assert False\n"


def check(kind, tmp_path, files, scope):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return kind().check("", TaskContract(goal="g", artifact_scope=scope), root=str(tmp_path))


@pytest.mark.parametrize("text, why", [
    (SKIP, "needs a printer"), ("import pytest\npytest.skip('not here', allow_module_level=True)\n", "not here"),
    ("import pytest\n\n@pytest.mark.xfail\ndef test_a():\n    assert False\n", "expected to fail")])
def test_tests_that_were_all_skipped_are_not_a_pass_and_the_reason_is_said(tmp_path, text, why):
    r = check(verifiers.PytestVerifier, tmp_path, {"work/test_a.py": text}, ["work"])
    assert (r.passed, r.score) == (False, 0.0) and "every test was skipped" in r.observation and why in r.observation


def test_one_passed_test_is_enough_even_when_the_summary_is_switched_off(tmp_path):
    files = {"work/test_a.py": SKIP, "work/test_b.py": GOOD, "work/pytest.ini": "[pytest]\naddopts = -q -q\n"}
    assert check(verifiers.PytestVerifier, tmp_path, files, ["work"]).passed


@pytest.mark.parametrize("files, scope, passed", [
    ({"work/test_a.py": GOOD, "lib/test_b.py": BAD}, ["work", "lib"], False),
    ({"work/test_a.py": GOOD, "lib/test_b.py": GOOD}, ["work", "lib"], True),
    ({"src/m.py": "X = 1\n", "tests/test_b.py": GOOD}, ["src", "tests"], True),
    ({"work/test_a.py": GOOD, "test_b.py": BAD}, ["work", "."], False),
    ({"work/test_a.py": GOOD, "work/deep/test_b.py": GOOD}, ["work", "work/deep", "not_made_yet"], True)])
def test_the_pytest_check_looks_at_every_folder(tmp_path, files, scope, passed):
    r = check(verifiers.PytestVerifier, tmp_path, files, scope)
    assert r.passed is passed, r.observation


def test_a_test_may_use_the_other_folder_of_the_task(tmp_path):
    files = {"src/shop.py": "PRICE = 3\n", "tests/test_b.py": "import os, sys\nsys.path.insert(0, os.path.join('..', 'src'))\n"
             "import shop\n\ndef test_a():\n    assert shop.PRICE == 3\n"}
    r = check(verifiers.PytestVerifier, tmp_path, files, ["src", "tests"])
    assert r.passed, r.observation


def test_the_ruff_check_looks_at_every_folder_and_names_what_it_left_out(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    files = {"work/a.py": "X = 1\n", "lib/b.py": "import os\n", "docs/a.md": "text\n", "setup.py": "import os\n"}
    r = check(verifiers.RuffVerifier, tmp_path, files, ["work", "docs", "lib"])
    assert not r.passed and "F401" in r.observation
    r = check(verifiers.RuffVerifier, tmp_path, {}, ["work", "docs", "setup.py"])
    assert r.passed and "Not checked" in r.observation and "setup.py" in r.observation


# ---- E8: the monitor says what it did not read

def test_the_monitor_says_how_much_of_a_long_task_it_did_not_read(ctx, task):
    for i in range(250):
        ctx.log.append(task.id, "model.thought", {"step": i})
    total = len(ctx.log.events(task.id))
    ctx.backends["review"].queue("clean")
    monitor.run_monitor(ctx, task.id)
    asked = ctx.backends["review"].prompts[-1]
    assert f"[{total - 200} earlier events are not shown]" in asked and '{"step": 249}' in asked and '{"step": 0}' not in asked
    [flag] = monitor.flags(ctx.conn, task.id)
    assert flag["severity"] == "unknown" and f"last 200 of {total} events" in flag["finding"]


# ---- E9, E10: files that the user writes

SECRET = "SuperSecretPw1"


@pytest.mark.parametrize("text, line", [
    (f'profile: mixed\nui:\n  theme: "https://me:{SECRET}@host/v1\n', 3),
    (f"profile: mixed\nui: {{theme: {SECRET}\n", 2), (f"profile: mixed\nui: *{SECRET}\n", 2),
    (f"profile: mixed\nui: !{SECRET} x\n", 2), (f"profile: mixed\nui: !!int {SECRET}\n", 2),
    ("profile: mixed\nui: 2026-13-45\n", 2), (f"profile: mixed\n{SECRET}\nui: x\n", 2),
    (f"- {SECRET}\n", 1), (f"{SECRET}\n", 1)])
def test_a_damaged_config_names_the_file_and_the_line_but_no_value(tmp_path, capsys, text, line):
    from agent.cli import main

    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    assert main(["--config", str(path), "status"]) == 1
    out = "".join(capsys.readouterr())
    assert SECRET not in out and "Traceback" not in out
    said_ = " ".join(out.split())
    assert "bad.yaml" in said_.replace(" ", "") and f"line {line}" in said_


def test_a_config_that_is_not_utf_8_names_the_line(tmp_path):
    (tmp_path / "bad.yaml").write_bytes(b"profile: mixed\nui: caf\xe9\n")
    with pytest.raises(ValueError, match="line 2 is not UTF-8"):
        load_config(tmp_path / "bad.yaml")


@pytest.mark.parametrize("cloud", ["{kind: claude_cli, model: opus, claude_cli: yes}", "{kind: [claude_cli], model: opus}"])
def test_a_wrong_kind_of_value_under_a_backend_is_named(tmp_path, cloud):
    (tmp_path / "bad.yaml").write_text(f"backends:\n  cloud: {cloud}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"backends\.cloud"):
        load_config(tmp_path / "bad.yaml")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_the_first_key_of_an_env_file_is_read_whatever_mark_it_starts_with(tmp_path, monkeypatch, encoding):
    for name in ("E5_FIRST", "E5_SECOND"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text("E5_FIRST=one\nE5_SECOND=two\n", encoding=encoding)
    load_dotenv(tmp_path / ".env")
    assert (os.environ.get("E5_FIRST"), os.environ.get("E5_SECOND")) == ("one", "two")


# ---- E11: a lock that could not be taken is not held

def test_a_lock_is_let_go_when_its_status_cannot_be_written(tmp_path, monkeypatch):
    def refuse(*a):
        raise PermissionError("another program has it open")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", refuse)
        m.setattr("agent.paths.time.sleep", lambda s: None)
        with pytest.raises(PermissionError):
            runlock.RunLock(tmp_path / "a.lock").acquire()
    runlock.RunLock(tmp_path / "a.lock").acquire().release()


def test_a_short_look_at_the_status_does_not_stop_a_lock(tmp_path, monkeypatch):
    real, tries = os.replace, []

    def busy(src, dest):
        tries.append(dest)
        if len(tries) < 3:
            raise PermissionError("another program has it open")
        real(src, dest)

    monkeypatch.setattr(os, "replace", busy)
    lock = runlock.RunLock(tmp_path / "a.lock").acquire()
    assert runlock.lock_status(lock.path)["held"]
    lock.release()


def test_a_released_lock_is_not_shown_as_held_while_a_reader_has_the_status_open(tmp_path):
    lock = runlock.RunLock(tmp_path / "a.lock").acquire()
    with open(runlock.status_path(lock.path), encoding="utf-8"):
        lock.release()
        assert not runlock.lock_status(lock.path)["held"]
    runlock.RunLock(tmp_path / "a.lock").acquire().release()


# ---- E12: an exact id of an older model

@pytest.mark.parametrize("model, thinking, effort", [
    ("claude-haiku-4-5", None, None), ("claude-haiku-4-5-20251001", None, None), ("claude-sonnet-4-5-20250929", None, None),
    ("claude-opus-4-5", None, "high"), ("claude-opus-4-6", {"type": "adaptive"}, "high"),
    ("claude-opus-5", {"type": "adaptive"}, "high"), ("claude-opus-9", {"type": "adaptive"}, "high")])
def test_an_exact_id_is_sent_only_what_that_model_takes(model, thinking, effort):
    b = claude("tool_use")
    b.model = model
    b.complete("p", "t")
    sent = b.client.messages.kwargs
    assert (sent.get("thinking"), (sent.get("output_config") or {}).get("effort")) == (thinking, effort)


@pytest.mark.parametrize("model, effort", [("claude-opus-4-5", "max"), ("claude-opus-4-6", "xhigh")])
def test_an_effort_that_an_exact_id_does_not_take_is_said_before_the_call(model, effort):
    b = AnthropicBackend("cloud", BackendConfig(kind="anthropic", model=model, effort=effort), client=NS(messages=None))
    with pytest.raises(BackendError, match=f"{model} does not accept effort '{effort}'"):
        b.complete("p", "t")
