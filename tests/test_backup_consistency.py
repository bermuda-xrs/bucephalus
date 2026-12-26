from __future__ import annotations

import os
import zipfile

import pytest

from agent.control import system
from agent.kernel import db
from agent.kernel.integrity import checkpoint
from agent.kernel.removal import remove_tasks
from agent.kernel.tasks import create_task, set_status
from agent.kernel.types import Budget, Taint, TaskContract, TaskStatus


def _task(ctx, goal="a goal"):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal=goal, artifact_scope=["work"]), Budget(usd=1.0, seconds=60))
    checkpoint(ctx.log, ctx.anchor, t.id)
    return t


def _finished(ctx):
    t = _task(ctx)
    set_status(ctx.conn, ctx.log, t, TaskStatus.DONE)
    checkpoint(ctx.log, ctx.anchor, t.id)
    return t


def _around_the_database_copy(monkeypatch, *changes):
    real, left = db.snapshot, list(changes)

    def copy(conn, dest):
        if left:
            left.pop(0)()
        out = real(conn, dest)
        if left:
            left.pop(0)()
        return out

    monkeypatch.setattr(db, "snapshot", copy)


def _restores(ctx, made):
    path = system.backups_dir() / made["name"]
    assert system.check(path)["problems"] == []
    system.restore(ctx, path)


def test_a_task_that_starts_while_a_backup_is_made_leaves_it_restorable(ctx, monkeypatch):
    _task(ctx)
    _around_the_database_copy(monkeypatch, lambda: _task(ctx, "before the copy"), lambda: _task(ctx, "after the copy"))
    _restores(ctx, system.backup(ctx))


def test_a_conversation_deleted_while_a_backup_is_made_leaves_it_restorable(ctx, monkeypatch):
    first, second = _finished(ctx), _finished(ctx)
    _around_the_database_copy(monkeypatch, lambda: remove_tasks(ctx, [first.id]), lambda: remove_tasks(ctx, [second.id]))
    _restores(ctx, system.backup(ctx))


def test_memory_written_while_a_backup_is_made_leaves_it_restorable(ctx, monkeypatch):
    ctx.memory.write("memory", "known before", Taint.USER)
    real, done = zipfile.ZipFile.write, []

    def write(self, src, arcname=None, *a, **k):
        real(self, src, arcname, *a, **k)
        if arcname == "memory/.fingerprint" and not done:
            done.append(ctx.memory.write("memory", "learned during", Taint.USER))

    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    made = system.backup(ctx)
    assert done
    assert system.check(system.backups_dir() / made["name"])["problems"] == []


def test_a_backup_of_a_damaged_record_is_kept_and_says_so(ctx):
    t = _task(ctx)
    ctx.conn.execute("UPDATE events SET payload_json='{}' WHERE task_id=? AND seq=0", (t.id,))
    ctx.conn.commit()
    made = system.backup(ctx)
    assert [b["name"] for b in system.listing()] == [made["name"]]
    assert any(t.id in p for p in made["problems"])


def test_two_backups_in_one_second_are_both_kept(ctx, monkeypatch):
    monkeypatch.setattr(system.time, "strftime", lambda fmt, *a: fmt.replace("%Y%m%d-%H%M%S", "20261223-120000"))
    a, b = system.backup(ctx), system.backup(ctx)
    assert a["name"] != b["name"]
    assert {x["name"] for x in system.listing()} == {a["name"], b["name"]}
    assert system.find(b["name"]).is_file()


def test_a_backup_that_fails_halfway_leaves_nothing_behind(ctx, monkeypatch):
    real = zipfile.ZipFile.write

    def write(self, src, arcname=None, *a, **k):
        if arcname == "chain.anchor":
            raise OSError("disk full")
        real(self, src, arcname, *a, **k)

    _task(ctx)
    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    with pytest.raises(OSError, match="disk full"):
        system.backup(ctx)
    assert system.listing() == [] and os.listdir(system.backups_dir()) == []


def test_checking_a_backup_does_not_hold_a_whole_file_in_memory(ctx, tmp_path):
    import tracemalloc

    big = 40_000_000
    _finished(ctx)
    path = system.backups_dir() / system.backup(ctx)["name"]
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr("memory/big.bin", bytes(big))
    tracemalloc.start()
    try:
        found = system.check(path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found["ok"], found
    assert peak < big / 4


def test_a_backup_with_a_damaged_file_is_still_refused(ctx):
    _finished(ctx)
    path = system.backups_dir() / system.backup(ctx)["name"]
    with zipfile.ZipFile(path) as z:
        info = z.getinfo("agent.db")
        name_len = len(info.filename)
    data = bytearray(path.read_bytes())
    middle = info.header_offset + 30 + name_len + info.compress_size // 2
    data[middle] ^= 0xFF
    path.write_bytes(data)
    assert not system.check(path)["ok"]
