from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request

import pytest
from test_channel import STRANGER, callback, message
from test_telegram_keeps_going import TOKEN, bot, said, serve, told, write_first  # noqa: F401

from agent.channel import telegram
from agent.channel.telegram import FakeTransport, HttpTransport, Quiet, TelegramBot, TransportError
from agent.kernel.tasks import load_task


@pytest.mark.parametrize("text", ["/start", "/help", "/start@bucephalus_bot", "/start ref-123", "/help@x more words", " /START\n"])
def test_start_and_help_are_answered_and_start_no_task(bot, text):  # noqa: F811
    assert bot.handle_update(message(text=text))["action"] == "helped"
    assert bot.ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    [m] = bot.tx.sent
    assert "task" in m["text"] and "$0.50" in m["text"] and len(m["text"]) < 600


@pytest.mark.parametrize("text", ["/startup fails in work/a.py, fix it", "start", "see /help and fix it", "/etc/hosts: what is it"])
def test_other_messages_are_still_tasks(bot, text):  # noqa: F811
    assert bot.handle_update(message(text=text))["action"] == "created"


def test_a_stranger_who_presses_start_still_gets_no_answer(bot):  # noqa: F811
    assert bot.handle_update(message(sender=STRANGER, text="/start"))["action"] == "dropped" and bot.tx.sent == []


def test_help_is_answered_also_when_the_queue_is_full(bot):  # noqa: F811
    bot.cfg.max_queue = 0
    assert bot.handle_update(message(text="/help"))["action"] == "helped"


def runs(bot, monkeypatch):  # noqa: F811
    real, ran = telegram.run_task, []

    def run(ctx, tid, due=None):
        r = real(ctx, tid, due=due)
        if r.status != "not_due":
            ran.append(tid)
        return r
    monkeypatch.setattr(telegram, "run_task", run)
    return ran


def parked(bot):  # noqa: F811
    tid = bot.handle_update(message(uid=1))["task_id"]
    write_first(bot)
    return tid


def answers(bot, tid):  # noqa: F811
    return [m["text"] for m in bot.tx.sent if m["text"].startswith(f"{tid} done")]


@pytest.mark.parametrize("approve", [True, False])
def test_a_decision_made_outside_the_chat_resumes_the_task_once(bot, monkeypatch, approve):  # noqa: F811
    monkeypatch.setattr(telegram, "ELSEWHERE_S", 0.0)
    ran, tid, since = runs(bot, monkeypatch), parked(bot), []

    def step():
        for a in bot.ctx.pending_approvals():
            bot.ctx.resolve_approval(a["id"], approve)
        if answers(bot, tid):
            since.append(time.monotonic())
        return bool(since) and since[-1] - since[0] > 2.5  # it looks a few times more
    assert serve(bot, step)
    assert len(ran) == 2 and len(answers(bot, tid)) == 1
    assert (bot.ctx.config.resolve("work/p.txt")).exists() is approve


def test_a_press_in_the_chat_runs_the_task_once_and_answers_once(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(telegram, "ELSEWHERE_S", 0.0)
    ran, tid, pressed, since = runs(bot, monkeypatch), parked(bot), [], []

    def step():
        for a in bot.ctx.pending_approvals():
            if not pressed and said(bot, "approval needed"):
                pressed.append(a["id"])
                bot.tx.updates.append(callback(a["id"], uid=2))
        if answers(bot, tid):
            since.append(time.monotonic())
        return bool(since) and since[-1] - since[0] > 2.5
    assert serve(bot, step)
    assert len(ran) == 2 and len(answers(bot, tid)) == 1


def test_a_task_that_the_console_finished_is_answered_in_the_chat_once(bot, monkeypatch):  # noqa: F811
    from agent.execute.loop import run_task

    tid = parked(bot)
    appr = bot.run(tid)["approval_id"]
    bot.ctx.resolve_approval(appr, True)
    run_task(bot.ctx, tid)
    ran = runs(bot, monkeypatch)
    bot._look()
    while bot.drain_once():
        pass
    bot._look()
    assert bot.drain_once() is None and ran == [] and len(answers(bot, tid)) == 1


def test_a_decision_whose_task_pauses_again_is_not_taken_up_for_ever(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(telegram, "ELSEWHERE_S", 0.0)
    tid = parked(bot)
    bot.ctx.resolve_approval(bot.run(tid)["approval_id"], True)
    tried = []
    monkeypatch.setattr(bot, "run", tried.append)
    for _ in range(5):
        bot._look()
        bot.drain_once()
    assert tried == [tid], "an answer that the run did not use must not start it again and again"


def test_a_fresh_decision_is_left_for_the_program_where_it_was_made(bot, monkeypatch):  # noqa: F811
    tid = parked(bot)
    bot.ctx.resolve_approval(bot.run(tid)["approval_id"], True)
    bot._look()
    assert bot.drain_once() is None and load_task(bot.ctx.conn, tid).status.value == "paused"
    now = time.time() + telegram.ELSEWHERE_S + 1
    monkeypatch.setattr(telegram.time, "time", lambda: now)
    bot._look()
    assert bot.drain_once() == tid and load_task(bot.ctx.conn, tid).status.value == "done"


def test_a_press_that_breaks_after_it_was_decided_still_resumes_the_task(bot, monkeypatch):  # noqa: F811
    from agent.kernel import integrity

    monkeypatch.setattr(telegram, "ELSEWHERE_S", 0.0)
    tid = parked(bot)
    appr = bot.run(tid)["approval_id"]
    bot.queued, real = True, integrity.checkpoint
    monkeypatch.setattr(integrity, "checkpoint", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        bot.handle_update(callback(appr))
    monkeypatch.setattr(integrity, "checkpoint", real)
    assert bot.drain_once() == tid and load_task(bot.ctx.conn, tid).status.value == "done"


def refuses(monkeypatch, body, reason="Conflict"):
    def opened(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 409, reason, {}, io.BytesIO(body))
    monkeypatch.setattr(urllib.request, "urlopen", opened)
    return Quiet(HttpTransport(TOKEN), TOKEN)


def test_what_telegram_says_about_a_refused_request_is_shown(monkeypatch):
    says = f"Conflict: can't use getUpdates while a webhook is active {TOKEN}"
    tx = refuses(monkeypatch, json.dumps({"ok": False, "error_code": 409, "description": says}).encode())
    with pytest.raises(TransportError) as e:
        tx.get_updates(0, 0)
    assert "a webhook is active" in str(e.value) and "Conflict" in str(e.value) and TOKEN not in str(e.value)


@pytest.mark.parametrize("body", [b"", b"<html>", b"[]", b'{"description": 5}', b"\xff\xfe"])
def test_a_refusal_without_a_description_keeps_its_reason(monkeypatch, body):
    with pytest.raises(TransportError, match="getUpdates failed: Conflict"):
        refuses(monkeypatch, body).get_updates(0, 0)


@pytest.mark.parametrize("final, shown", [('{"answer": "Hi!"}', "Hi!"), ('{"a": 1}', '"a": 1')])
def test_the_answer_is_shown_as_text(bot, final, shown):  # noqa: F811
    tid = bot.handle_update(message())["task_id"]
    bot.ctx.backends["cloud"].queue(f"<final>{final}</final>")
    bot.run(tid)
    [text] = answers(bot, tid)
    assert shown in text and "{'" not in text and '{"answer"' not in text


def test_an_answer_sent_after_a_restart_is_shown_as_text_too(bot):  # noqa: F811
    tid = bot.handle_update(message())["task_id"]
    bot.ctx.backends["cloud"].queue('<final>{"answer": "Hi!"}</final>')
    send, bot.tx.send_message = bot.tx.send_message, lambda *a, **k: (_ for _ in ()).throw(TransportError("down"))
    bot.run(tid)
    bot.tx.send_message = send
    again = TelegramBot(bot.ctx, FakeTransport())
    assert serve(again, lambda: said(again, "Hi!")) and not said(again, '{"answer"')
