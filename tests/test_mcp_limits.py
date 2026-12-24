from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from agent import retries
from agent.config import McpServerConfig
from agent.execute import mcp
from agent.execute.loop import run_task
from agent.execute.mcp import McpError, McpServer, attach
from agent.proc import kill_tree, process_table

SERVER = '''
import json, os, subprocess, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def reply(rid, text):
    send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}})

calls = 0
for line in sys.stdin:
    m = json.loads(line)
    rid, method = m.get("id"), m.get("method")
    if rid is None:
        continue
    if method != "tools/call":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        continue
    calls += 1
    BODY
'''


def _is_running(pid):
    return pid in {p for p, _, _ in process_table()}


def _gone(pid, within_s=15):
    deadline = time.time() + within_s
    while time.time() < deadline and _is_running(pid):
        time.sleep(0.2)
    return not _is_running(pid)


@pytest.fixture
def server(tmp_path):
    made = []

    def go(body="pass", timeout_s=30):
        path = tmp_path / "server.py"
        path.write_text(SERVER.replace("TOOLS", "[]").replace("BODY", body.replace("\n", "\n    ")), encoding="utf-8")
        s = McpServer("s", McpServerConfig(argv=[sys.executable, str(path)], timeout_s=timeout_s), str(tmp_path))
        made.append(s)
        s.start()
        return s

    yield go
    for s in made:
        if s.proc is not None:
            kill_tree(s.proc.pid)
        closing = threading.Thread(target=s.close, daemon=True)
        closing.start()
        closing.join(20)
        assert not closing.is_alive(), "close() is stuck"


def _call(s, within_s, **args):
    out = []
    t = threading.Thread(target=lambda: out.append(s.call("t", args)), daemon=True)
    t.start()
    t.join(within_s)
    assert out, f"the call was still waiting after {within_s} s"
    return out[0]


# S13


def test_a_server_that_stops_reading_is_held_to_the_time_limit(server):
    s = server("reply(rid, 'one')\ntime.sleep(600)", timeout_s=3)
    assert _call(s, 20)["ok"]
    assert "timed out" in _call(s, 20, x="x" * 5_000_000)["error"]
    assert not s.running



def test_a_server_that_floods_us_is_held_to_the_time_limit(server):
    s = server("while True: send({'jsonrpc': '2.0', 'method': 'notifications/message'})", timeout_s=2)
    assert "timed out" in _call(s, 20)["error"]
    assert not s.running


@pytest.mark.parametrize("flood", ["send({'method': 'notifications/message', 'params': 'x' * 1000})",
                                   "sys.stdout.write('x' * 1000)",
                                   "send({'method': 'ping', 'id': 1, 'params': 'x' * 1000})"])
def test_a_flood_ends_the_server_long_before_the_time_limit(server, monkeypatch, flood):
    monkeypatch.setattr(mcp, "MAX_FLOOD", 2_000_000, raising=False)
    monkeypatch.setattr(mcp, "MAX_LINE", 1_000_000)
    s = server(f"while True: {flood}", timeout_s=120)
    r = _call(s, 40)
    assert "without an answer" in r["error"] and not s.running, r


def test_an_ordinary_stream_of_messages_before_the_answer_is_fine(server):
    s = server("for i in range(5000): send({'method': 'notifications/progress', 'params': i})\nreply(rid, 'done')")
    assert _call(s, 40) == {"ok": True, "content": "done"}


def test_an_endless_error_line_is_not_kept(server):
    s = server("sys.stderr.write('e' * 3_000_000)\nsys.stderr.flush()\nreply(rid, 'done')")
    assert _call(s, 40)["ok"]
    assert len(s.stderr_tail) <= 2000


CHILD = ("import os; open('child.tmp', 'w').write(str(os.getpid())); os.rename('child.tmp', 'child.pid'); "
         "import time; time.sleep(600)")
STARTS_A_CHILD = (f"subprocess.Popen([sys.executable, '-c', {CHILD!r}])\n"
                  "while not os.path.exists('child.pid'): time.sleep(0.05)\n")


def test_closing_a_server_ends_the_programs_it_started(server, tmp_path):
    s = server(STARTS_A_CHILD + "reply(rid, 'started')")
    assert _call(s, 40)["ok"]
    child = int((tmp_path / "child.pid").read_text())
    try:
        assert _is_running(child)
        s.close()
        assert _gone(child)
    finally:
        kill_tree(child)


def test_a_server_that_ends_by_itself_leaves_no_program_behind(server, tmp_path):
    s = server(STARTS_A_CHILD + "sys.stderr.write('bye')\nsys.stderr.flush()\nos._exit(3)", timeout_s=10)
    r = _call(s, 40)
    child = int((tmp_path / "child.pid").read_text())
    try:
        assert not r["ok"] and _gone(child), r
    finally:
        kill_tree(child)


# S14


def test_a_reply_of_two_million_characters_is_shortened_and_the_server_lives(server):
    s = server("reply(rid, 'x' * 2_000_000 if calls == 1 else 'still here')")
    r = _call(s, 40)
    assert r["ok"] and r["content"].startswith("xxx") and len(r["content"]) < mcp.MAX_RESULT_CHARS + 300
    assert f"{2_000_000 - mcp.MAX_RESULT_CHARS} more characters" in r["content"][-300:]
    assert _call(s, 40)["content"] == "still here"


def test_a_large_picture_is_named_with_its_size_and_the_text_beside_it_is_kept(server):
    s = server("send({'id': rid, 'result': {'content': [{'type': 'image', 'data': 'A' * 3_000_000},"
               " {'type': 'text', 'text': 'the page title'}]}})")
    assert _call(s, 40)["content"] == "[image omitted: 3000000 characters]\nthe page title"


def test_a_reply_over_the_hard_limit_is_dropped_and_the_server_lives(server, monkeypatch):
    monkeypatch.setattr(mcp, "MAX_LINE", 500_000)
    s = server("reply(rid, 'x' * 1_500_000 if calls == 1 else 'still here')")
    r = _call(s, 40)
    assert not r["ok"] and "over 500000 characters" in r["error"], r
    assert _call(s, 40)["content"] == "still here"


def test_a_reply_with_half_a_character_in_it_can_still_be_sent_on(server):
    s = server("reply(rid, chr(0xD83D) + ' ok')")
    _call(s, 40)["content"].encode("utf-8")


# S15


GOOD = {"name": "good", "inputSchema": {"properties": {"a": {"type": "string"}}}}


def _attach(ctx, task, tmp_path, *tools):
    path = tmp_path / "lists.py"
    path.write_text(SERVER.replace("TOOLS", f"json.loads({json.dumps(tools)!r})").replace("BODY", "pass"), encoding="utf-8")
    ctx.config.mcp_servers = {"s": McpServerConfig(argv=[sys.executable, str(path)])}


@pytest.mark.parametrize("schema", [
    {"properties": {"a": {}}, "required": [{"a": 1}]},
    {"properties": {"a": {}}, "required": [["a"]]},
    {"properties": {"": {}}},
    {"properties": {"p" * 65: {}}},
    {"properties": {f"p{i}": {} for i in range(500)}},
    {"properties": ["a"]},
    "a string",
])
def test_a_tool_with_an_odd_description_is_disabled_alone_and_the_user_is_told(ctx, task, tmp_path, schema):
    _attach(ctx, task, tmp_path, {"name": "odd", "inputSchema": schema}, GOOD)
    ctx.backends["cloud"].queue('<final>{"answer": "ok"}</final>')
    assert run_task(ctx, task.id).status.startswith("done")
    assert ctx.tools.get("mcp__s__odd") is None and ctx.tools.get("mcp__s__good") is not None
    told = [n["text"] for n in retries.recent(ctx, 0)]
    assert len(told) == 1 and "odd" in told[0] and "MCP server s" in told[0], told


def test_a_tool_without_arguments_is_not_odd(ctx, task, tmp_path):
    _attach(ctx, task, tmp_path, {"name": "a"}, {"name": "b", "inputSchema": None}, {"name": "c", "inputSchema": {}},
            {"name": "d", "inputSchema": {"type": "object", "properties": {}, "required": []}})
    attach(ctx, task)
    assert {n for n in ctx.tools.names() if n.startswith("mcp__")} == {f"mcp__s__{c}" for c in "abcd"}
    assert retries.recent(ctx, 0) == []


def test_a_name_from_a_server_is_cleaned_before_a_person_sees_it(ctx, task, tmp_path):
    _attach(ctx, task, tmp_path, {"name": "x\x1b[2J\u202egone"}, {"name": ["not", "text"]}, GOOD)
    attach(ctx, task)
    seen = json.dumps(retries.recent(ctx, 0), ensure_ascii=False) + "".join(
        r[0] for r in ctx.conn.execute("SELECT payload_json FROM events WHERE type='mcp.skipped'"))
    assert "gone" in seen and "\x1b" not in seen and "u001b" not in seen and "\u202e" not in seen and "u202e" not in seen
    assert ctx.tools.get("mcp__s__good") is not None


def test_many_refused_tools_make_one_message(ctx, task, tmp_path):
    _attach(ctx, task, tmp_path, *[{"name": f"bad {i}"} for i in range(50)], GOOD)
    attach(ctx, task)
    [told] = [n["text"] for n in retries.recent(ctx, 0)]
    assert "50" in told


def test_an_argument_may_have_the_name_of_one_of_ours(ctx, task, tmp_path):
    _attach(ctx, task, tmp_path, {"name": "t", "inputSchema": {"properties": {"task": {}, "ctx": {}}}})
    attach(ctx, task)
    [s] = ctx.mcp_servers
    s.call = lambda tool, args: args
    assert ctx.tools.get("mcp__s__t").fn(ctx, task, **{"task": "1", "ctx": "2"}) == {"task": "1", "ctx": "2"}


def test_an_enum_value_that_is_not_json_is_dropped():
    assert "enum" not in mcp._schema({"properties": {"x": {"enum": [1.0, float("nan")]}}})["properties"]["x"]
    assert "enum" not in mcp._schema({"properties": {"x": {"enum": []}}})["properties"]["x"]


def test_the_test_page_shows_a_servers_words_cleaned(ctx, tmp_path):
    from agent.control.mcp_page import test as check

    _attach(ctx, None, tmp_path, {"name": "a\x1b[2J", "description": "one\u202etwo"})
    [t] = check(ctx, "s")["tools"]
    assert t["name"] == "a [2J" and t["description"] == "one two"


def test_an_error_from_a_server_is_cleaned(server):
    s = server("send({'id': rid, 'error': {'message': 'bad' + chr(27) + '[2J'}})")
    with pytest.raises(McpError) as e:
        s.request("tools/call", {}, 30)
    assert str(e.value) == "bad [2J"
