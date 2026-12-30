from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi import HTTPException

from agent import desktop
from agent.control.server.aside import aside


def test_a_busy_route_does_not_hold_the_close(ctx, workspace, task, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def hang(*_a, **_k):
        entered.set()
        assert release.wait(30)
        raise RuntimeError("released")

    monkeypatch.setattr(ctx.backends["cloud"], "complete", hang)
    server, thread, port = desktop.start_server(ctx, "127.0.0.1")
    token = server.config.app.state.token

    def call():
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/tasks/{task.id}/plan", method="POST", data=b"",
            headers={"Authorization": "Bearer " + token})
        try:
            urllib.request.urlopen(req, timeout=30)
        except OSError:
            pass

    client = threading.Thread(target=call, daemon=True)
    client.start()
    try:
        assert entered.wait(20), "the model was never called"
        desktop.shutdown(server, thread, timeout_s=8)
        assert not thread.is_alive(), "the server kept running"
    finally:
        release.set()
        client.join(10)
        if thread.is_alive():
            desktop.shutdown(server, thread, timeout_s=8)


def test_aside_passes_on_a_result_and_an_exception():
    def boom():
        raise HTTPException(409, "busy")

    async def go():
        assert await aside(lambda: 7) == 7
        with pytest.raises(HTTPException) as e:
            await aside(boom)
        assert e.value.status_code == 409

    asyncio.run(go())


def test_the_thread_stays_quiet_when_its_answer_comes_after_the_loop_has_closed():
    ready, finish = threading.Event(), threading.Event()
    caught = []

    def fn():
        ready.set()
        assert finish.wait(20)
        return 1

    def hook(args):
        caught.append(args.exc_value)

    old = threading.excepthook
    threading.excepthook = hook
    try:
        async def go():
            asyncio.create_task(aside(fn))
            deadline = time.monotonic() + 20
            while not ready.is_set():
                if time.monotonic() > deadline:
                    raise AssertionError("the thread never started")
                await asyncio.sleep(0.01)
        asyncio.run(go())
        finish.set()
        time.sleep(0.3)
        assert caught == []
    finally:
        threading.excepthook = old
        finish.set()


def test_a_server_that_is_being_tested_ends_with_the_console(tmp_path):
    from agent.proc import _alive

    note = tmp_path / "pid"
    server = f"import os, pathlib, time; pathlib.Path({str(note)!r}).write_text(str(os.getpid())); time.sleep(100)"
    console = f"""
import pathlib, sys, threading, time
from types import SimpleNamespace
from agent.config import McpServerConfig
from agent.control import mcp_page
cfg = McpServerConfig(argv=[sys.executable, "-c", {server!r}])
ctx = SimpleNamespace(config=SimpleNamespace(mcp_servers={{"slow": cfg}}, root="."))
threading.Thread(target=mcp_page.test, args=(ctx, "slow"), daemon=True).start()
note, end = pathlib.Path({str(note)!r}), time.monotonic() + 15
while not (note.exists() and note.read_text()) and time.monotonic() < end:
    time.sleep(0.05)
"""
    src = str(Path(desktop.__file__).parents[1])
    subprocess.run([sys.executable, "-c", console], cwd=tmp_path, env={**os.environ, "PYTHONPATH": src}, timeout=60, check=True)
    pid, end = int(note.read_text()), time.monotonic() + 10
    while _alive(pid) and time.monotonic() < end:
        time.sleep(0.05)
    assert not _alive(pid)
