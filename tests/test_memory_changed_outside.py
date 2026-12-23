from __future__ import annotations

import argparse
import io
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from agent.execute.tools.lookup import tool_memory_consolidate, tool_memory_write
from agent.memory import cli, store
from agent.memory.store import INTACT, TAMPERED, UNRECORDED, check_fingerprint, record_fingerprint

SRC = str(Path(store.__file__).resolve().parents[2])
OUTSIDE = "- [user] a line nobody here wrote\n"


@pytest.fixture
def changed(ctx, task):
    assert tool_memory_write(ctx, task, "a known fact")["ok"]
    ctx.memory.path("memory").write_text(OUTSIDE, encoding="utf-8")
    assert check_fingerprint(ctx.memory) == TAMPERED
    return ctx


def _memory(ctx, *argv):
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())
    out = io.StringIO()
    args = parser.parse_args(["memory", *argv])
    return args.fn(ctx, args, Console(file=out, width=500)), out.getvalue()


@pytest.mark.parametrize("write", [lambda c, t: tool_memory_write(c, t, "a new fact"), tool_memory_consolidate])
def test_the_agent_cannot_write_memory_that_was_changed_outside(changed, task, write):
    out = write(changed, task)
    assert out["ok"] is False and "memory --accept" in out["error"]
    assert changed.memory.read_raw("memory") == OUTSIDE
    assert check_fingerprint(changed.memory) == TAMPERED


def test_memory_that_was_never_accepted_is_not_accepted_by_a_write(ctx, task):
    ctx.memory.path("memory").write_text(OUTSIDE, encoding="utf-8")
    assert tool_memory_write(ctx, task, "a new fact")["ok"] is False
    assert check_fingerprint(ctx.memory) == UNRECORDED


def test_after_a_person_accepts_the_change_the_agent_writes_again(changed, task):
    assert _memory(changed, "--accept")[0] == 0
    assert tool_memory_write(changed, task, "a new fact")["ok"]
    assert [e.text for e in changed.memory.entries("memory")] == ["a line nobody here wrote", "a new fact"]
    assert check_fingerprint(changed.memory) == INTACT


def test_forgetting_a_word_that_matches_nothing_accepts_nothing(changed):
    code, out = _memory(changed, "--forget", "no such word")
    assert code == 0 and "nothing matched" in out
    assert check_fingerprint(changed.memory) == TAMPERED


def test_forgetting_a_line_someone_else_added_still_clears_it(changed):
    assert _memory(changed, "--forget", "nobody here wrote")[0] == 0
    assert changed.memory.entries("memory") == [] and check_fingerprint(changed.memory) == INTACT


def test_forgetting_one_line_does_not_accept_the_others(changed):
    changed.memory.path("memory").write_text(OUTSIDE + "- [user] another line nobody knows\n", encoding="utf-8")
    code, out = _memory(changed, "--forget", "nobody here wrote")
    assert code == 0 and "memory --accept" in out
    assert [e.text for e in changed.memory.entries("memory")] == ["another line nobody knows"]
    assert check_fingerprint(changed.memory) == TAMPERED


def test_text_that_is_not_a_memory_line_still_waits_and_is_shown(changed):
    from agent.control import panels

    changed.memory.path("user").write_text("free text nobody here wrote\n", encoding="utf-8")
    assert _memory(changed, "--forget", "a line nobody")[0] == 0
    assert check_fingerprint(changed.memory) == TAMPERED
    assert "free text nobody here wrote" in _memory(changed)[1]
    assert {t["tier"]: t["other"] for t in panels.memory(changed)["tiers"]} == {"user": ["free text nobody here wrote"], "memory": []}
    assert "free text nobody here wrote" in _memory(changed, "--accept")[1]


@pytest.mark.parametrize("argv", [(), ("--accept",), ("--forget", "seen")])
def test_nothing_in_memory_can_hide_itself_in_the_terminal(changed, argv):
    changed.memory.path("memory").write_text("- [user] seen [red]a[/x] \x1b[2Kb\u202e\n", encoding="utf-8")
    changed.memory.path("user").write_text("free \x1b[1A\u200btext\n", encoding="utf-8")
    out = _memory(changed, *argv)[1]
    assert "seen [red]a[/x] \\x1b[2Kb\\u202e" in out and not {"\x1b", "\u202e", "\u200b"} & set(out)
    assert argv[:1] == ("--forget",) or "free \\x1b[1A\\u200btext" in out


def test_the_console_says_when_memory_still_waits_after_forgetting(changed):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    changed.memory.path("memory").write_text(OUTSIDE + "- [user] another line nobody knows\n", encoding="utf-8")
    app = create_app(changed)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.token}"})
    r = c.post("/memory/forget", json={"text": "nobody here wrote"}).json()
    assert len(r["removed"]) == 1 and r["blessing"] == TAMPERED


def test_tidying_memory_leaves_it_accepted(ctx, task):
    tool_memory_write(ctx, task, "a fact")
    ctx.memory.path("memory").write_text("- [user] a fact\n- [user] a fact\n", encoding="utf-8")
    record_fingerprint(ctx.memory)
    code, out = _memory(ctx, "--consolidate")
    assert code == 0 and "2 -> 1" in out
    assert check_fingerprint(ctx.memory) == INTACT


def test_tidying_memory_that_was_changed_outside_is_refused(changed):
    code, out = _memory(changed, "--consolidate")
    assert code == 1 and "memory --accept" in out
    assert check_fingerprint(changed.memory) == TAMPERED


def test_two_processes_writing_memory_at_once_lose_no_entry(ctx):
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "from agent.kernel.types import Taint\n"
            "from agent.memory.store import MemoryStore\n"
            "for i in range(20): MemoryStore(sys.argv[2]).write('memory', f'{sys.argv[3]}{i}', Taint.USER)")
    running = [subprocess.Popen([sys.executable, "-c", code, SRC, str(ctx.memory.root), who], stderr=subprocess.PIPE,
                                text=True) for who in "AB"]
    errors = [p.communicate(timeout=120)[1] for p in running]
    assert [p.returncode for p in running] == [0, 0], errors
    assert {e.text for e in ctx.memory.entries("memory")} == {f"{who}{i}" for who in "AB" for i in range(20)}
    assert check_fingerprint(ctx.memory) == INTACT
