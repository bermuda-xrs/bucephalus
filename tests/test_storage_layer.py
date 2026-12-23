from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from agent.execute import sandbox
from agent.kernel.db import snapshot
from agent.kernel.events import EventLog
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract
from agent.security.capabilities import gate_tool_call


def _task(ctx, scope):
    return create_task(ctx.conn, ctx.log,
                       TaskContract(goal="mine", artifact_scope=scope),
                       Budget(usd=1.0, seconds=60))


def _tasks_in(path, task_id) -> int:
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT COUNT(*) FROM tasks WHERE id=?",
                         (task_id,)).fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        c.close()


@pytest.mark.parametrize("scope", [["."], []], ids=["root-scope", "no-scope"])
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_the_database_cannot_be_read_as_a_file(ctx, scope, suffix):
    ctx.config.isolate_retrieval = True
    me = _task(ctx, scope)
    rel = os.path.relpath(str(Path(ctx.config.db_path)) + suffix, ctx.config.root)
    d = gate_tool_call(ctx, me, ctx.tools.get("read_file"), {"path": rel})
    assert d.verdict == "deny", (
        f"read_file({rel!r}) reads every other task's goals and answers")


def test_an_anchor_moved_off_its_conventional_name_is_still_protected(ctx):
    ctx.config.anchor_path = str(Path(ctx.config.root) / "elsewhere" / "chain.dat")
    me = _task(ctx, ["."])
    d = gate_tool_call(ctx, me, ctx.tools.get("write_file"),
                       {"path": "elsewhere/chain.dat", "content": "x"})
    assert d.verdict == "deny"


def test_ordinary_files_in_scope_are_unaffected(ctx):
    me = _task(ctx, ["."])
    d = gate_tool_call(ctx, me, ctx.tools.get("read_file"),
                       {"path": "work/notes.txt"})
    assert d.verdict == "allow"


@pytest.fixture
def copy_mode(monkeypatch):
    def refuse(*a, **k):
        raise OSError("symlinks unavailable")
    monkeypatch.setattr(sandbox.os, "symlink", refuse)


def test_a_scoped_database_arrives_in_the_sandbox_with_its_newest_rows(
        tmp_path, copy_mode):
    src = tmp_path / "data.db"
    held = sqlite3.connect(str(src), isolation_level=None)
    held.execute("PRAGMA journal_mode=WAL")
    held.execute("PRAGMA wal_autocheckpoint=0")
    held.execute("CREATE TABLE t(v TEXT)")
    held.execute("INSERT INTO t VALUES ('in the wal')")
    try:
        assert Path(str(src) + "-wal").exists(), "precondition: a live database"
        entry = sandbox.link_into(str(tmp_path / "box"), str(src))
        assert entry["mode"] == "copy"
        c = sqlite3.connect(entry["dest"])
        try:
            rows = c.execute("SELECT v FROM t").fetchall()
        except sqlite3.OperationalError:
            rows = []
        c.close()
        assert rows == [("in the wal",)], "the sandbox saw a stale database"
    finally:
        held.close()


def test_rows_the_sandboxed_program_left_in_its_wal_come_back(tmp_path, copy_mode):
    src = tmp_path / "data.db"
    c = sqlite3.connect(str(src))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(v TEXT)")
    c.commit()
    c.close()

    entry = sandbox.link_into(str(tmp_path / "box"), str(src))
    inside = sqlite3.connect(entry["dest"], isolation_level=None)
    inside.execute("PRAGMA wal_autocheckpoint=0")
    inside.execute("INSERT INTO t VALUES ('written in the sandbox')")
    try:
        sandbox._copy_back([entry])
    finally:
        inside.close()

    c = sqlite3.connect(str(src))
    assert c.execute("SELECT v FROM t").fetchall() == [("written in the sandbox",)]
    c.close()


def test_a_stale_sidecar_beside_the_original_is_removed_on_copy_back(
        tmp_path, copy_mode):
    src = tmp_path / "data.bin"
    src.write_bytes(b"main")
    entry = sandbox.link_into(str(tmp_path / "box"), str(src))
    Path(str(src) + "-wal").write_bytes(b"frames left by an earlier crash")
    Path(entry["dest"]).write_bytes(b"main, changed")
    sandbox._copy_back([entry])
    assert not Path(str(src) + "-wal").exists()


def test_a_snapshot_keeps_the_rows_a_file_copy_loses(ctx, task, tmp_path):
    db = Path(ctx.config.db_path)
    assert Path(str(db) + "-wal").exists(), "precondition: a live database"
    ev = tmp_path / "evidence"
    ev.mkdir()
    naive = ev / "copied.db"
    shutil.copy(db, naive)
    snap = snapshot(ctx.conn, ev / "snap.db")

    assert _tasks_in(snap, task.id) == 1
    assert _tasks_in(naive, task.id) == 0, (
        "precondition for the comparison: if a plain copy keeps the row, the "
        "WAL was checkpointed and this test no longer shows what it claims")
    c = sqlite3.connect(str(snap))
    assert EventLog(c).verify(task.id)[0] is True, "and the chain survives it"
    c.close()


def test_a_snapshot_refuses_to_overwrite_evidence(ctx, tmp_path):
    dest = tmp_path / "snap.db"
    dest.write_text("earlier evidence", encoding="utf-8")
    with pytest.raises(FileExistsError):
        snapshot(ctx.conn, dest)
    assert dest.read_text(encoding="utf-8") == "earlier evidence"


@pytest.fixture
def copied(tmp_path, copy_mode):
    src = tmp_path / "work"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("old", encoding="utf-8")
    (src / "sub" / "b.txt").write_text("old", encoding="utf-8")
    entry = sandbox.link_into(str(tmp_path / "box"), str(src))
    return src, Path(entry["dest"]), entry


def test_a_file_saved_during_the_run_keeps_what_was_saved(copied):
    src, box, entry = copied
    (src / "a.txt").write_text("saved by a person", encoding="utf-8")
    (box / "sub" / "b.txt").write_text("from the program", encoding="utf-8")
    kept = []
    assert sandbox._copy_back([entry], kept) == [str(src / "sub" / "b.txt")]
    assert (src / "a.txt").read_text(encoding="utf-8") == "saved by a person"
    assert (src / "sub" / "b.txt").read_text(encoding="utf-8") == "from the program" and kept == []


def test_a_file_both_sides_changed_keeps_the_outside_one_and_says_so(copied):
    src, box, entry = copied
    (src / "a.txt").write_text("saved by a person", encoding="utf-8")
    (box / "a.txt").write_text("from the program", encoding="utf-8")
    (src / "new.txt").write_text("made by a person", encoding="utf-8")
    (box / "new.txt").write_text("made by the program", encoding="utf-8")
    kept = []
    assert sandbox._copy_back([entry], kept) == []
    assert (src / "a.txt").read_text(encoding="utf-8") == "saved by a person"
    assert (src / "new.txt").read_text(encoding="utf-8") == "made by a person"
    assert sorted(kept) == [str(src / "a.txt"), str(src / "new.txt")]


def test_a_file_deleted_outside_during_the_run_stays_deleted(copied):
    src, _, entry = copied
    (src / "a.txt").unlink()
    sandbox._copy_back([entry], [])
    assert not (src / "a.txt").exists()


def test_an_untouched_database_keeps_the_journal_written_outside(copied, tmp_path):
    src, _, entry = copied
    (src / "a.txt-wal").write_bytes(b"rows written during the run")
    sandbox._copy_back([entry], [])
    assert (src / "a.txt-wal").read_bytes() == b"rows written during the run"


def test_a_run_reports_the_files_it_did_not_replace(tmp_path, copy_mode):
    import threading
    import time

    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("old", encoding="utf-8")

    def save_when_running():
        for _ in range(600):
            if (work / "up.txt").exists():
                break
            time.sleep(0.05)
        (work / "a.txt").write_text("saved by a person", encoding="utf-8")
        (work / "go.txt").write_text("", encoding="utf-8")

    t = threading.Thread(target=save_when_running)
    t.start()
    up, go = str(work / "up.txt"), str(work / "go.txt")
    r = sandbox.run_sandboxed(f"import os, time\nopen({up!r}, 'w').close()\n"
                              f"while not os.path.exists({go!r}): time.sleep(0.05)\n"
                              "open('work/a.txt', 'w').write('from the program')", [str(work)], timeout_s=60)
    t.join()
    assert r["returncode"] == 0, r["stderr"]
    assert (work / "a.txt").read_text(encoding="utf-8") == "saved by a person"
    assert any("a.txt" in n and "changed outside" in n for n in r["notes"])
