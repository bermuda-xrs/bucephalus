from __future__ import annotations

import hashlib
import os
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent import keystore, runlock
from agent.control import config_page, files, system
from agent.runlock import RunLock


@pytest.fixture(autouse=True)
def _no_copilot_token(monkeypatch):
    for k in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)


def _rmtree_raises(monkeypatch):
    monkeypatch.setattr("agent.scratch.CLEAN_S", 0)
    real = os.rmdir

    def rmdir(path, *a, **k):
        if Path(path).name.startswith("tmp"):
            raise PermissionError(13, "in use")
        return real(path, *a, **k)

    monkeypatch.setattr(os, "rmdir", rmdir)


def _unlink_raises(monkeypatch, pred):
    real = Path.unlink

    def unlink(self, *a, **k):
        if pred(self):
            raise PermissionError(13, "in use")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_a_good_backup_is_kept_when_its_temp_folder_cannot_be_removed(ctx, monkeypatch):
    _rmtree_raises(monkeypatch)
    made = system.backup(ctx)
    dest = system.backups_dir() / made["name"]
    assert dest.is_file() and made["problems"] == []


def test_checking_a_good_backup_still_says_ok_when_the_temp_folder_cannot_be_removed(ctx, monkeypatch):
    path = system.backups_dir() / system.backup(ctx)["name"]
    _rmtree_raises(monkeypatch)
    found = system.check(path)
    assert found["ok"] is True and found["problems"] == []


def test_a_restore_that_finished_is_not_reported_as_failed_when_the_temp_folder_cannot_be_removed(
        ctx, task, monkeypatch):
    from agent.kernel.integrity import checkpoint

    checkpoint(ctx.log, ctx.anchor, task.id)
    zip_path = system.backups_dir() / system.backup(ctx)["name"]
    db = ctx.config.resolve_state(ctx.config.db_path)
    _rmtree_raises(monkeypatch)
    out = system.restore(ctx, zip_path)
    assert out["restored"] == zip_path.name
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    c.close()


def test_a_failed_backup_still_names_the_write_error_when_the_part_cannot_be_removed(ctx, monkeypatch):
    real_write = zipfile.ZipFile.write

    def write(self, src, arcname=None, *a, **k):
        if arcname == "agent.db":
            raise OSError("disk full")
        return real_write(self, src, arcname, *a, **k)

    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    _unlink_raises(monkeypatch, lambda p: p.name.endswith(".part"))
    with pytest.raises(OSError, match="disk full"):
        system.backup(ctx)


def test_an_edit_that_cannot_write_still_says_so_when_the_temp_file_cannot_be_removed(
        ctx, task, workspace, monkeypatch):
    target = workspace / "a.txt"
    target.write_bytes(b"old\n")
    real_replace = os.replace

    def replace(src, dst, *a, **k):
        if Path(src).suffix == ".edit":
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    _unlink_raises(monkeypatch, lambda p: p.suffix == ".edit")
    with pytest.raises(files.Unwritable, match="cannot write"):
        files.edit(ctx, task, "work/a.txt", "new\n", hashlib.sha256(b"old\n").hexdigest())


def test_a_config_write_error_is_kept_when_the_temp_file_cannot_be_removed(ctx, tmp_path, monkeypatch):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({
        "profile": "mixed",
        "backends": {"cloud": {"kind": "mock", "model": "exec-1"},
                     "review": {"kind": "mock", "model": "rev-1"}},
        "autonomy": {"auto_review": False, "plan_required": False},
        "limits": {"max_steps": 6},
        "long_files": "pages",
    }), encoding="utf-8")
    ctx.config.source_path = str(p)
    store = {}
    prop = config_page.propose(ctx, store, {"limits.max_steps": 8})
    assert prop["error"] is None and prop["hash"]
    real_replace = os.replace

    def replace(src, dst, *a, **k):
        if Path(src).name.startswith("config-") and Path(src).suffix == ".part":
            raise OSError("disk full")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    _unlink_raises(monkeypatch, lambda path: path.name.startswith("config-") and path.suffix == ".part")
    with pytest.raises(OSError, match="disk full"):
        config_page.apply(ctx, store, prop["hash"], config_page.PHRASE, [])


def test_a_key_save_error_is_kept_when_the_temp_file_cannot_be_removed(monkeypatch):
    keystore.put("FIRST", "one")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(keystore, "replace_file", boom)
    _unlink_raises(monkeypatch, lambda p: p.name.startswith("keys-") and p.suffix == ".part")
    with pytest.raises(OSError, match="disk full"):
        keystore.put("SECOND", "two")


def test_releasing_a_lock_does_not_raise_and_clears_it_when_closing_the_file_fails(tmp_path, monkeypatch):
    lock = RunLock(tmp_path / "m.lock").acquire()
    real_close = lock._fh.close

    def boom(*a, **k):
        real_close(*a, **k)
        raise OSError("in use")

    monkeypatch.setattr(lock._fh, "close", boom)
    lock.release()
    assert lock._fh is None and lock not in runlock._HELD
    RunLock(tmp_path / "m.lock").acquire().release()


def test_a_finished_copilot_answer_is_kept_when_disconnect_or_stop_raises(monkeypatch, caplog):
    import logging

    from test_copilot import FakeClient, FakeSdk, FakeSession, backend, ev, usage

    caplog.set_level(logging.ERROR, "agent.models.copilot")

    async def boom_disconnect(self):
        self.disconnected = True
        raise OSError("disconnect")

    async def boom_stop(self):
        self.stopped = True
        raise OSError("stop")

    monkeypatch.setattr(FakeSession, "disconnect", boom_disconnect)
    monkeypatch.setattr(FakeClient, "stop", boom_stop)
    sdk = FakeSdk(ev("assistant.message", content="hello"), usage())
    r = backend(sdk).complete("s", "t")
    assert r.text == "hello" and sdk.clients[0].stopped
    assert "disconnect" in caplog.text and "stop" in caplog.text


def test_a_failed_copilot_turn_still_reports_the_first_error_when_cleanup_raises(monkeypatch):
    from agent.models.base import BackendError
    from test_copilot import FakeClient, FakeSdk, FakeSession, backend

    async def boom_disconnect(self):
        raise OSError("disconnect")

    async def boom_stop(self):
        raise OSError("stop")

    monkeypatch.setattr(FakeSession, "disconnect", boom_disconnect)
    monkeypatch.setattr(FakeClient, "stop", boom_stop)
    with pytest.raises(BackendError, match="the model died"):
        backend(FakeSdk(send_error=RuntimeError("the model died"))).complete("s", "t")


def test_a_signed_in_user_is_not_shown_as_signed_out_when_stop_raises(monkeypatch):
    from test_copilot import FakeClient, FakeSdk, backend

    async def boom_stop(self):
        self.stopped = True
        raise OSError("stop")

    monkeypatch.setattr(FakeClient, "stop", boom_stop)
    snap = SimpleNamespace(is_unlimited_entitlement=False, entitlement_requests=300, used_requests=12)
    s = backend(FakeSdk(quota=SimpleNamespace(quota_snapshots={"premium_interactions": snap}))).login()
    assert s == {"logged_in": True, "plan": "12/300 premium requests"}
