from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from agent import gitmode
from agent.execute import isolate
from agent.execute.isolate import IsolationUnavailable
from agent.execute.tools.files import _save


def _rmtree_refuses(monkeypatch, prefix):
    real = os.rmdir

    def refuse(path, *a, **k):
        if Path(path).name.startswith(prefix):
            raise PermissionError(13, "in use")
        return real(path, *a, **k)

    monkeypatch.setattr(os, "rmdir", refuse)
    monkeypatch.setattr("agent.scratch.CLEAN_S", 0, raising=False)


def _unlink_refuses_part(monkeypatch):
    real = Path.unlink

    def refuse(self, *a, **k):
        if self.name.endswith(".part"):
            raise PermissionError("in use")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)


def test_a_probe_folder_that_cannot_be_removed_is_not_taken_as_git_refusing(monkeypatch):
    gitmode.attr_source_honoured.cache_clear()
    _rmtree_refuses(monkeypatch, "bucephalus-attrprobe-")

    def fake_run(argv, *a, **k):
        out = "probe: filter: unspecified\n" if "check-attr" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(gitmode.subprocess, "run", fake_run)
    try:
        assert gitmode.attr_source_honoured() is True
    finally:
        gitmode.attr_source_honoured.cache_clear()


def test_a_written_tree_is_kept_when_the_temporary_folder_cannot_be_removed(tmp_path, monkeypatch):
    _rmtree_refuses(monkeypatch, "bucephalus-gitmode-")
    monkeypatch.setattr(gitmode, "git", lambda *a, **k: subprocess.CompletedProcess(a, 0, "treehash\n", ""))
    assert gitmode.scope_tree(tmp_path, tmp_path, ["work"], "") == "treehash"


def test_a_written_file_is_kept_when_the_part_file_cannot_be_removed(tmp_path, monkeypatch):
    _unlink_refuses_part(monkeypatch)
    p = tmp_path / "a.txt"
    n = _save(p, "hello")
    assert p.read_text(encoding="utf-8") == "hello" and n == 5


def test_a_setup_error_is_kept_when_the_part_file_cannot_be_removed(tmp_path, monkeypatch):
    _unlink_refuses_part(monkeypatch)
    rootfs = tmp_path / "rootfs.tar.gz"
    rootfs.write_bytes(b"x")
    image = tmp_path / "iso" / "base.tar"
    calls, removed = [], []
    real_rmtree = isolate.shutil.rmtree

    def rmtree(path, *a, **k):
        removed.append(path)
        return real_rmtree(path, *a, **k)

    def wsl(args, stdin=None, timeout=None):
        calls.append(list(args))
        if args[0] == "--import":
            Path(args[2]).mkdir(parents=True, exist_ok=True)
        if args[0] == "--export":
            Path(args[2]).write_bytes(b"partial")
            return 1, b"export failed"
        return 0, b""

    monkeypatch.setattr(isolate.shutil, "rmtree", rmtree)
    with pytest.raises(IsolationUnavailable, match="export"):
        isolate.setup(rootfs, wsl=wsl, image=image)
    assert any(c[0] == "--unregister" for c in calls) and removed


def test_wait_or_close_failing_does_not_hide_why_the_program_was_refused():
    winjob = pytest.importorskip("agent.execute.winjob")

    class Stream:
        def close(self):
            raise OSError("in use")

    class Proc:
        stdin = Stream()
        stdout = Stream()
        stderr = Stream()

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("child", timeout)

    class K32:
        def CloseHandle(self, job):
            pass

    with pytest.raises(winjob.JobError, match="never ran"):
        winjob._refuse(Proc(), K32(), 1)
        raise winjob.JobError(5, "AssignProcessToJobObject failed; the child never ran")
