from __future__ import annotations

import threading
from io import StringIO
from types import SimpleNamespace

from rich.console import Console
from test_channel import make_cfg

from agent import keystore
from agent.channel.cli import cmd_channel
from agent.channel.telegram import FakeTransport, TelegramBot
from agent.context import AgentContext
from agent.tui import app as tui
from agent.tui.app import BucephalusTUI


def _bot(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.channels.telegram.poll_timeout_s = 0
    ctx = AgentContext(cfg)
    return TelegramBot(ctx, FakeTransport()), ctx


def test_a_stop_while_a_task_is_working_says_the_bot_is_waiting(tmp_path):
    bot, ctx = _bot(tmp_path)
    hold, inside, said = threading.Event(), threading.Event(), []

    def drain():
        inside.set()
        hold.wait(30)

    bot.drain_once = drain
    stop, err = threading.Event(), []

    def go():
        try:
            bot.work_queue(stop, 0.01, say=lambda m: (said.append(m), hold.set()))
        except BaseException as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        assert inside.wait(20), "the worker never started"
        stop.set()
        t.join(20)
        assert not t.is_alive() and err == []
        assert len(said) == 1
        msg = said[0]
        assert "still working" in msg and "minute" in msg
        assert "Ctrl+C" in msg and "next start" in msg
    finally:
        hold.set()
        stop.set()
        t.join(2)
        ctx.close()
    assert not t.is_alive()


def test_a_stop_with_nothing_running_says_nothing(tmp_path):
    bot, ctx = _bot(tmp_path)
    said, err = [], []
    stop = threading.Event()
    stop.set()

    def go():
        try:
            bot.work_queue(stop, 0.01, say=said.append)
        except BaseException as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        t.join(2)
        assert not t.is_alive() and err == [] and said == []
    finally:
        stop.set()
        t.join(2)
        ctx.close()
    assert not t.is_alive()


def test_ctrl_c_again_during_that_wait_ends_it_without_a_traceback(tmp_path, monkeypatch):
    bot, ctx = _bot(tmp_path)
    hold, inside, said = threading.Event(), threading.Event(), []

    def drain():
        inside.set()
        hold.wait(30)

    bot.drain_once = drain
    real_join = threading.Thread.join

    def join(self, timeout=None):
        if getattr(self, "name", None) == "telegram-queue" and timeout == 60:
            hold.set()
            raise KeyboardInterrupt
        return real_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", join)
    stop, err = threading.Event(), []

    def go():
        try:
            bot.work_queue(stop, 0.01, say=said.append)
        except BaseException as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        assert inside.wait(20), "the worker never started"
        stop.set()
        t.join(20)
        assert not t.is_alive() and err == []
        assert len(said) == 1 and "still working" in said[0]
    finally:
        hold.set()
        stop.set()
        t.join(2)
        ctx.close()
    assert not t.is_alive()


def test_ctrl_c_at_the_channel_command_prints_no_traceback(tmp_path, monkeypatch):
    ctx = AgentContext(make_cfg(tmp_path))
    monkeypatch.setattr(keystore, "get", lambda *a, **k: "token")
    seen = []

    class Boom:
        def serve_forever(self, say=None):
            seen.append(say)
            raise KeyboardInterrupt

    monkeypatch.setattr("agent.channel.telegram.build", lambda ctx: Boom())
    try:
        out = Console(file=StringIO(), width=200)
        assert cmd_channel(ctx, SimpleNamespace(), out) == 0
        assert seen and callable(seen[0])
        seen[0]("probe")
        assert "probe" in out.file.getvalue()
        assert "KeyboardInterrupt" not in out.file.getvalue()
    finally:
        ctx.close()


def test_closing_the_interface_while_a_task_is_working_says_so(ctx, monkeypatch, capsys):
    hold = threading.Event()
    t = threading.Thread(target=hold.wait, args=(30,), daemon=True)
    t.start()
    real_join = threading.Thread.join

    def join(self, timeout=None):
        if self is t:
            hold.set()
        return real_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", join)
    monkeypatch.setattr(BucephalusTUI, "run", lambda self: self._threads.append((t, None)))
    tui.run(ctx)
    assert not t.is_alive()
    assert "still working" in capsys.readouterr().out
    tui.run(ctx)
    assert capsys.readouterr().out == "", "nothing was running"
