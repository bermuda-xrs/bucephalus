from __future__ import annotations

import argparse
import io
import threading

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from agent.control.server import create_app
from agent.execute.tools.lookup import tool_memory_consolidate, tool_memory_write
from agent.kernel import search
from agent.kernel.integrity import verify_memory
from agent.kernel.types import Taint
from agent.memory import cli
from agent.memory.store import (INTACT, TAMPERED, MemoryTooLarge, check_fingerprint, forget,
                                record_fingerprint)

OWN = "# How I work\n\n- [user] an old fact\n  Always ask before you deploy.\n- [user] a second fact\nSigned, me"


def _accepted(store, text, tier="memory"):
    store.path(tier).write_text(text, encoding="utf-8")
    record_fingerprint(store)


def _cli(ctx, *argv):
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())
    out = io.StringIO()
    args = parser.parse_args(["memory", *argv])
    return args.fn(ctx, args, Console(file=out, width=500)), out.getvalue()


def _console(ctx):
    app = create_app(ctx)
    return TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {app.state.token}"})


def _found(ctx, word):
    return [(h.snippet, h.taint) for h in search.find(ctx.conn, word, layers=["memory"])]


def test_free_text_a_person_accepted_survives_a_memory_write_in_its_place(ctx, task):
    _accepted(ctx.memory, OWN)
    assert tool_memory_write(ctx, task, "a new fact")["ok"]
    assert ctx.memory.read_raw("memory") == OWN + "\n- [user] a new fact\n"
    assert check_fingerprint(ctx.memory) == INTACT


def test_free_text_survives_tidying(ctx, task):
    _accepted(ctx.memory, OWN + "\n- [user] an old fact\n")
    assert tool_memory_consolidate(ctx, task)["ok"]
    assert ctx.memory.read_raw("memory") == OWN + "\n"


def test_forgetting_a_line_leaves_free_text_alone(ctx):
    _accepted(ctx.memory, OWN)
    assert forget(ctx.memory, "old fact") == ["memory: an old fact"]
    assert ctx.memory.read_raw("memory") == OWN.replace("- [user] an old fact\n", "")
    assert check_fingerprint(ctx.memory) == INTACT


def test_forgetting_does_not_accept_free_text_that_still_waits(ctx):
    ctx.memory.path("memory").write_text(OWN, encoding="utf-8")
    forget(ctx.memory, "fact")
    assert "Always ask before you deploy." in ctx.memory.read_raw("memory")
    assert check_fingerprint(ctx.memory) != INTACT


def test_free_text_counts_toward_the_limit_and_the_oldest_entries_make_room(ctx):
    own = "x" * (ctx.memory.cap("memory") - 60)
    _accepted(ctx.memory, f"- [user] {'old ' * 5}\n{own}\n")
    out = ctx.memory.write("memory", "new " * 8, Taint.USER)
    assert out["consolidated"] == ["- [user] " + ("old " * 5).strip()]
    assert ctx.memory.read_raw("memory") == f"{own}\n{out['stored']}\n"
    assert out["chars"] <= out["cap"] and out["entries"] == 1


@pytest.mark.parametrize("change", [lambda s: s.write("memory", "a new fact", Taint.USER),
                                    lambda s: s.consolidate("memory")])
def test_when_free_text_alone_fills_the_file_nothing_is_dropped_and_it_says_so(ctx, change):
    full = "- [user] an old fact\n" + "x" * ctx.memory.cap("memory") + "\n"
    _accepted(ctx.memory, full)
    with pytest.raises(MemoryTooLarge, match="MEMORY.md .* nothing was changed"):
        change(ctx.memory)
    assert ctx.memory.read_raw("memory") == full and check_fingerprint(ctx.memory) == INTACT


def test_the_tools_and_the_command_line_report_a_full_file(ctx, task):
    _accepted(ctx.memory, "x" * ctx.memory.cap("memory") + "\n")
    _accepted(ctx.memory, "- [user] a [b]\n- [user] a [b]\n", "user")
    assert "nothing was changed" in tool_memory_write(ctx, task, "a new fact")["error"]
    assert "nothing was changed" in tool_memory_consolidate(ctx, task)["error"]
    code, out = _cli(ctx, "--consolidate")
    assert code == 1 and "nothing was changed" in out
    assert "user: 2 -> 1" in out and "dropped - [user] a [b]" in out


def test_writing_a_known_fact_again_never_drops_that_fact(ctx):
    _accepted(ctx.memory, "- [user] a known fact\n- [user] " + "x" * 2150 + "\n- [user] " + "y" * 100 + "\n")
    ctx.memory.write("memory", "a known fact", Taint.USER)
    assert "a known fact" in [e.text for e in ctx.memory.entries("memory")]


@pytest.mark.parametrize("how", [lambda c: _cli(c, "--forget", "walrus"),
                                 lambda c: _console(c).post("/memory/forget", json={"text": "walrus"})])
def test_a_forgotten_line_is_gone_from_the_search_index(ctx, task, how):
    tool_memory_write(ctx, task, "the walrus eats clams")
    tool_memory_write(ctx, task, "the heron eats fish")
    assert _found(ctx, "walrus")
    how(ctx)
    assert _found(ctx, "walrus") == [] and _found(ctx, "heron")


@pytest.mark.parametrize("how", [lambda c: _cli(c, "--accept"), lambda c: _console(c).post("/memory/accept")])
def test_an_accepted_change_is_in_the_search_index(ctx, task, how):
    tool_memory_write(ctx, task, "the walrus eats clams")
    ctx.memory.path("memory").write_text("- [user] the heron eats fish\n", encoding="utf-8")
    how(ctx)
    assert _found(ctx, "walrus") == []
    assert _found(ctx, "heron") == [("the heron eats fish", Taint.USER)]


def test_tidying_from_the_command_line_updates_the_search_index(ctx):
    _accepted(ctx.memory, "- [user] the walrus eats clams\n- [user] the walrus eats clams\n")
    search.sync_memory(ctx.conn, ctx.memory)
    assert len(_found(ctx, "walrus")) == 2
    _cli(ctx, "--consolidate")
    assert len(_found(ctx, "walrus")) == 1


def test_memory_nobody_accepted_is_not_indexed_as_trusted(ctx, task):
    tool_memory_write(ctx, task, "the walrus eats clams")
    ctx.memory.path("memory").write_text("- [trusted] the heron eats fish\n", encoding="utf-8")
    search.sync_memory(ctx.conn, ctx.memory)
    assert _found(ctx, "heron") == [("the heron eats fish", Taint.UNTRUSTED)]


class _MidWrite:
    def __init__(self, store, monkeypatch):
        self.written, self.go_on = threading.Event(), threading.Event()
        from agent.memory.store import _bless

        def slow(s):
            self.written.set()
            assert self.go_on.wait(30)
            return _bless(s)

        monkeypatch.setattr("agent.memory.store._bless", slow)
        self.thread = threading.Thread(target=store.write, args=("memory", "a new fact", Taint.USER))

    def __enter__(self):
        self.thread.start()
        assert self.written.wait(30)
        return self

    def __exit__(self, *exc):
        self.go_on.set()
        self.thread.join(30)


@pytest.fixture
def written(ctx):
    ctx.memory.write("memory", "a known fact", Taint.USER)
    return ctx


def _events(ctx, task):
    return [e["type"] for e in ctx.log.events(task.id) if e["type"].startswith("memory.")]


def test_a_task_that_starts_during_a_memory_write_waits_and_gets_its_memory(written, task, monkeypatch):
    with _MidWrite(written.memory, monkeypatch) as w:
        threading.Timer(0.3, w.go_on.set).start()
        snap = written.freeze_memory(task.id)
    assert "a known fact" in snap["memory"] and "a new fact" in snap["memory"]
    assert _events(written, task) == []


def test_a_task_that_cannot_get_the_memory_lock_says_busy_and_not_tampered(written, task, monkeypatch):
    monkeypatch.setattr("agent.memory.store.READ_WAIT_S", 0.1)
    with _MidWrite(written.memory, monkeypatch):
        assert written.freeze_memory(task.id) == {"memory": "", "user": ""}
    assert _events(written, task) == ["memory.busy"]
    assert "PID" in written.log.last(task.id, "memory.busy")["payload"]["why"]


def test_the_memory_a_task_gets_is_the_memory_that_was_checked(written, task, monkeypatch):
    from agent.memory import store

    real = store.check_fingerprint

    def then_someone_edits(s, *a):
        state = real(s, *a)
        s.path("memory").write_text("- [user] a line nobody accepted\n", encoding="utf-8")
        return state

    monkeypatch.setattr(store, "check_fingerprint", then_someone_edits)
    assert written.freeze_memory(task.id)["memory"] == "- [user] a known fact"


def test_the_integrity_check_does_not_call_a_write_in_progress_tampering(written, monkeypatch):
    with _MidWrite(written.memory, monkeypatch) as w:
        threading.Timer(0.3, w.go_on.set).start()
        assert verify_memory(written.memory) is None


def test_a_held_lock_does_not_hide_changed_memory_from_the_integrity_check(written, monkeypatch):
    monkeypatch.setattr("agent.memory.store.READ_WAIT_S", 0.1)
    written.memory.path("memory").write_text("- [user] a line nobody accepted\n", encoding="utf-8")
    assert check_fingerprint(written.memory) == TAMPERED
    with written.memory.lock():
        assert verify_memory(written.memory)["severity"] == "critical"
