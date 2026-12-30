from __future__ import annotations

import io
import json
import threading
import traceback
import urllib.error
import urllib.request

import pytest
from test_channel import channel_task, make_cfg, message

from agent import retries
from agent.channel import telegram
from agent.channel.telegram import FakeTransport, HttpTransport, Quiet, TelegramBot, TransportError
from agent.context import AgentContext
from agent.kernel.tasks import load_task

TOKEN = "123456:secret-bot-token"


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(retries, "wait_s", lambda n, after: 0.0)
    cfg = make_cfg(tmp_path)
    cfg.channels.telegram.poll_timeout_s = 0
    ctx = AgentContext(cfg)
    yield TelegramBot(ctx, FakeTransport())
    ctx.close()


def run_queue(bot, done, say=None, timeout=20):
    stop, err = threading.Event(), []

    def go():
        try:
            bot.work_queue(stop, 0.01, say=say)
        except BaseException as e:  # noqa: BLE001
            err.append(e)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        return done.wait(timeout)
    finally:
        stop.set()
        t.join(15)
        assert not t.is_alive() and err == []


def told(ctx):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications ORDER BY created_at, rowid") if "text" in json.loads(r[0])]


def goals(ctx):
    return [load_task(ctx.conn, r[0]).contract.goal
            for r in ctx.conn.execute("SELECT id FROM tasks ORDER BY created_at, rowid")]


def flooded(seconds, method="sendMessage"):
    e = TransportError(f"{method} failed: Too Many Requests")
    e.after = float(seconds)
    return e


def raising(e):
    raise e


@pytest.mark.parametrize("body, after", [
    ({"ok": False, "parameters": {"retry_after": 7}, "description": "Too Many Requests: retry after 7"}, 7.0),
    ({"ok": False}, 0.0),
    ({"parameters": {"retry_after": -3}}, 0.0),
    ({"parameters": {"retry_after": True}}, 0.0),
    ({"parameters": {"retry_after": "soon"}}, 0.0),
    ({"parameters": []}, 0.0),
    ([], 0.0),
    ("<html>", 0.0),
])
def test_the_wait_that_telegram_asks_for_is_read_and_the_token_stays_out(monkeypatch, body, after):
    raw = json.dumps(body).encode() if body != "<html>" else b"<html>"

    def opened(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(raw))

    monkeypatch.setattr(urllib.request, "urlopen", opened)
    with pytest.raises(TransportError) as ei:
        Quiet(HttpTransport(TOKEN), TOKEN).send_message(1, "x")
    assert ei.value.after == after
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(ei.value))


def test_a_flooded_send_waits_the_seconds_telegram_asked(bot, monkeypatch):
    seen = []
    monkeypatch.setattr(retries, "wait_s", lambda n, after: seen.append(after) or 0.0)
    n, real = [0], bot.tx.send_message

    def send(chat, text, buttons=None):
        n[0] += 1
        if n[0] == 1:
            raising(flooded(12))
        return real(chat, text, buttons=buttons)

    bot.tx.send_message = send
    assert bot._send(7000, "hello")
    assert seen == [12.0]


def test_a_flood_wait_does_not_send_another_telegram_message_about_the_retry(bot, monkeypatch):
    monkeypatch.setenv(bot.cfg.token_env, "t0ken")
    extra = FakeTransport()
    monkeypatch.setattr(telegram, "HttpTransport", lambda token, base=telegram.API: extra)
    n, real = [0], bot.tx.send_message

    def send(chat, text, buttons=None):
        n[0] += 1
        if n[0] == 1:
            raising(flooded(12))
        return real(chat, text, buttons=buttons)

    bot.tx.send_message = send
    assert bot._send(7000, "hello")
    assert extra.sent == []
    telegram.send_to_allowed(bot.ctx, "probe")
    assert extra.sent and extra.sent[-1]["text"] == "probe"


def test_a_flooded_poll_waits_the_seconds_telegram_asked(bot, monkeypatch):
    seen, done = [], threading.Event()
    monkeypatch.setattr(retries, "wait_s", lambda n, after: seen.append((n, after)) or done.set() or 0.0)

    def boom(offset, timeout):
        raising(flooded(9, "getUpdates"))

    bot.tx.get_updates = boom
    assert run_queue(bot, done)
    assert any(after == 9.0 for _, after in seen)


def test_parts_of_a_long_question_wait_between_sends(bot, monkeypatch):
    monkeypatch.setattr(telegram, "PART_S", 2.5)
    waited = []
    bot._stop.wait = lambda timeout=None: waited.append(timeout)
    task = channel_task(bot.ctx)
    bot._bind(task.id, 7000)
    bot.ctx.request_approval(task, bot.ctx.tools.get("write_file"),
                             {"path": "work/x.txt", "content": "y"}, "needs you", 0, preview="x" * 9000)
    bot._ask(task.id, bot.ctx.pending_approvals()[0]["id"])
    assert len(bot.tx.sent) > 1
    assert waited == [2.5] * (len(bot.tx.sent) - 1)


def test_the_pause_between_parts_is_a_little_over_a_second():
    assert 1 < telegram.PART_S < 2


def test_a_conflict_names_the_webhook_and_the_other_program(bot):
    bot.tx.get_updates = lambda *a, **k: (_ for _ in ()).throw(TransportError("getUpdates failed: Conflict"))
    said, done = [], threading.Event()

    def say(m):
        said.append(m)
        done.set()

    assert run_queue(bot, done, say=say)
    text = said[0]
    assert "webhook" in text.lower() and "deleteWebhook" in text
    assert "program" in text
    assert "Telegram is not read" in text
    assert any("deleteWebhook" in t for t in told(bot.ctx))


def test_the_first_failed_read_is_printed(bot):
    bot.tx.get_updates = lambda *a, **k: (_ for _ in ()).throw(TransportError("getUpdates failed: Unauthorized"))
    said, done = [], threading.Event()

    def say(m):
        said.append(m)
        done.set()

    assert run_queue(bot, done, say=say)
    assert "Unauthorized" in said[0] and "Telegram is not read" in said[0]


def test_the_first_start_skips_old_messages_and_says_so(bot):
    bot.tx.updates = [message(text="from setup", uid=3), message(text="also old", uid=7)]
    bot._skip_unseen = True
    said, done, calls = [], threading.Event(), []
    real = bot.tx.get_updates

    def gu(offset, timeout):
        calls.append((offset, timeout))
        return real(offset, timeout)

    bot.tx.get_updates = gu

    def say(m):
        said.append(m)
        done.set()

    assert run_queue(bot, done, say=say)
    assert calls[0] == (-1, 0)
    assert len(said) == 1 and "skipped" in said[0]
    assert goals(bot.ctx) == []
    assert bot.offset == 8
    assert bot.ctx.conn.execute(
        "SELECT update_id FROM channel_updates WHERE channel=?", ("telegram",)).fetchone()[0] == 7


def test_a_failed_first_skip_is_tried_again_before_anything_is_handled(bot):
    skips = [0]
    bot.tx.updates = [message(text="from setup", uid=3)]
    bot._skip_unseen = True
    real = bot.tx.get_updates
    created = threading.Event()

    def gu(offset, timeout):
        if offset == -1:
            skips[0] += 1
            if skips[0] < 2:
                raise TransportError("getUpdates failed: no route")
        if offset != -1 and not any(u.get("update_id") == 10 for u in bot.tx.updates):
            bot.tx.updates.append(message(text="after start", uid=10))
        return real(offset, timeout)

    bot.tx.get_updates = gu
    real_h = bot.handle_update

    def handle(u):
        out = real_h(u)
        if out.get("action") == "created":
            created.set()
        return out

    bot.handle_update = handle
    assert run_queue(bot, created)
    assert skips[0] == 2
    assert goals(bot.ctx) == ["after start"]


def test_a_row_means_the_next_message_is_still_handled(bot):
    bot.tx.updates = [message(text="first", uid=1)]
    assert bot.poll_once()[0]["action"] == "created"
    bot.tx.updates = [message(text="second", uid=2)]
    calls = []
    real = bot.tx.get_updates
    bot.tx.get_updates = lambda o, t: calls.append((o, t)) or real(o, t)
    bot._skip_old()
    assert bot.poll_once()[0]["action"] == "created"
    assert (-1, 0) not in calls
    assert goals(bot.ctx)[-1] == "second"


def test_the_real_start_is_what_skips_old_messages(bot, monkeypatch):
    seen = []

    def wq(stop, idle_s=0.5, say=None):
        seen.append(bot._skip_unseen)
        stop.set()

    monkeypatch.setattr(bot, "work_queue", wq)
    bot.serve_forever()
    assert seen == [True]
