from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error

import pytest
from test_channel import callback, make_cfg, message

from agent import retries
from agent.channel import telegram
from agent.channel.telegram import FakeTransport, TelegramBot, TransportError
from agent.context import AgentContext
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.runlock import task_lock

TOKEN = "123456:secret-bot-token"


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(retries, "MAX_WAIT_S", 0.01)
    cfg = make_cfg(tmp_path)
    cfg.channels.telegram.poll_timeout_s = 0
    ctx = AgentContext(cfg)
    yield TelegramBot(ctx, FakeTransport())
    ctx.close()


def serve(bot, until, timeout=20):
    stop = threading.Event()
    t = threading.Thread(target=bot.work_queue, args=(stop, 0.01), daemon=True)
    t.start()
    end = time.time() + timeout
    try:
        while time.time() < end and t.is_alive() and not until():
            time.sleep(0.02)
        return until()
    finally:
        stop.set()
        t.join(30)


def told(ctx):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications ORDER BY created_at, rowid") if "text" in json.loads(r[0])]


def said(bot, text):
    return any(text in m["text"] for m in bot.tx.sent)


def fails(real, times, e=TransportError("sendMessage failed: timed out")):
    left = [times]

    def call(*a, **k):
        if left[0]:
            left[0] -= 1
            raise e
        return real(*a, **k)
    return call


def write_first(bot):
    bot.ctx.backends["cloud"].queue('<action tool="write_file">' + json.dumps({"path": "work/p.txt", "content": "own words"})
                                    + "</action>", '<final>{"answer": "done"}</final>')


def test_a_task_that_starts_at_once_still_answers_in_its_chat(bot, monkeypatch):
    def slow(*a, **k):
        task = create_task(*a, **k)
        time.sleep(0.5)  # the worker looks for new tasks all this time
        return task

    monkeypatch.setattr(telegram, "create_task", slow)
    bot.tx.updates = [message(text="quick one", uid=1)]
    assert serve(bot, lambda: said(bot, " done"), timeout=8), "the answer was sent nowhere"


def test_a_failed_poll_is_tried_again_and_the_user_is_told(bot):
    bot.tx.updates = [message(text="after the blip", uid=1)]
    bot.tx.get_updates = fails(bot.tx.get_updates, 2, TransportError("getUpdates failed: no route"))
    assert serve(bot, lambda: said(bot, " done")), "the bot ended at the first failed poll"
    assert len([t for t in told(bot.ctx) if "no route" in t]) == 1, "one message for one break"
    assert "telegram.trouble" in {r["kind"] for r in retries.recent(bot.ctx, 0)}, "the console shows it"


def test_a_message_that_cannot_be_sent_does_not_stop_the_queue(bot):
    first = bot.handle_update(message(text="one", uid=1))["task_id"]
    second = bot.handle_update(message(text="two", uid=2))["task_id"]
    real = bot.tx.send_message

    def send(chat, text, buttons=None):
        if text.startswith(f"{first} "):
            raise TransportError("sendMessage failed: gone")
        return real(chat, text, buttons=buttons)

    bot.tx.send_message = send
    assert serve(bot, lambda: said(bot, f"{second} done")), "the second task never ran"
    lines = [t for t in told(bot.ctx) if "gone" in t]
    assert len(lines) == bot.ctx.config.limits.max_retries + 1 and "not tried again" in lines[-1]


def test_an_answer_that_fails_once_still_arrives(bot):
    tid = bot.handle_update(message(uid=1))["task_id"]
    bot.tx.send_message = fails(bot.tx.send_message, 1)
    bot.run(tid)
    assert said(bot, f"{tid} done")


def test_a_task_that_cannot_start_is_given_up_after_the_retries_and_the_next_one_runs(bot, monkeypatch):
    first = bot.handle_update(message(text="one", uid=1))["task_id"]
    second = bot.handle_update(message(text="two", uid=2))["task_id"]
    real, tries = telegram.run_task, []

    def run(ctx, tid, **k):
        if tid == first:
            tries.append(tid)
            raise OSError("the lock folder is gone")
        return real(ctx, tid, **k)

    monkeypatch.setattr(telegram, "run_task", run)
    assert serve(bot, lambda: said(bot, f"{second} done") and load_task(bot.ctx.conn, first).status.value == "failed")
    assert len(tries) == bot.ctx.config.limits.max_retries + 1
    assert len([t for t in told(bot.ctx) if "lock folder" in t]) == len(tries)


def test_an_approved_task_goes_on_after_a_restart(bot):
    tid = bot.handle_update(message(uid=1))["task_id"]
    write_first(bot)
    appr = bot.run(tid)["approval_id"]
    bot.queued = True
    assert bot.handle_update(callback(appr))["action"] == "approve"
    again = TelegramBot(bot.ctx, FakeTransport())
    assert serve(again, lambda: said(again, f"{tid} done")), "nobody ran the approved task"


def test_an_approval_counts_also_when_telegram_does_not_take_the_reply_to_the_press(bot):
    tid = bot.handle_update(message(uid=1))["task_id"]
    write_first(bot)
    appr = bot.run(tid)["approval_id"]
    bot.tx.answer_callback = fails(bot.tx.answer_callback, 9, TransportError("query is too old"))
    assert bot.handle_update(callback(appr))["action"] == "approve"
    assert load_task(bot.ctx.conn, tid).status.value == "done"


@pytest.mark.parametrize("restarted", [False, True])
def test_a_lower_message_number_after_a_quiet_week_is_heard(bot, monkeypatch, restarted):
    bot.tx.updates = [message(uid=9_000)]
    assert bot.poll_once()[0]["action"] == "created"
    bot.tx.updates = [message(text="after the holidays", uid=70)]
    assert bot.poll_once() == [], "Telegram gives only the numbers from the one we name"
    now = time.time() + 8 * 86400
    monkeypatch.setattr(telegram.time, "time", lambda: now)
    b = TelegramBot(bot.ctx, bot.tx) if restarted else bot
    assert [g["action"] for g in b.poll_once()] == ["created"]
    assert b.offset == 71 and TelegramBot(bot.ctx, bot.tx).offset == 71, "it goes on from the new numbers"


def test_a_low_message_number_is_remembered_when_the_list_is_full(bot, monkeypatch):
    monkeypatch.setattr(telegram, "MAX_SEEN_UPDATES", 3)
    for n in (100, 101, 102, 5):
        assert bot._claim(n)
    assert not bot._claim(5)


@pytest.mark.parametrize("error", [
    http.client.InvalidURL(f"URL can't contain control characters. '/bot{TOKEN}/getUpdates'"),
    ValueError(f"unknown url type: 'x/bot{TOKEN}/getUpdates'"),
    urllib.error.URLError(f"no host for /bot{TOKEN}/getUpdates")])
def test_a_failed_request_never_shows_the_bot_token(bot, monkeypatch, error, caplog):
    monkeypatch.setenv(bot.cfg.token_env, TOKEN)
    monkeypatch.setattr(telegram.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(error))
    real = telegram.build(bot.ctx)
    for call in (lambda: real.tx.get_updates(0, 0), lambda: real.tx.send_message(1, "x"), lambda: real.tx.answer_callback("1", "x")):
        with pytest.raises(TransportError) as e:
            call()
        assert TOKEN not in str(e.value) and "failed" in str(e.value)
    serve(real, lambda: told(bot.ctx))
    assert told(bot.ctx) and TOKEN not in caplog.text
    assert not any(TOKEN in line for line in bot.ctx.conn.iterdump())


def _child_asks(ctx, parent):
    child = create_task(ctx.conn, ctx.log, TaskContract(goal="part", artifact_scope=["work"]), Budget(usd=0.1, seconds=60),
                        parent_id=parent)
    aid = ctx.request_approval(child, ctx.tools.get("write_file"), {"path": "work/c.txt", "content": "of the child"}, "needs you", 0)
    ctx.log.append(parent, "delegation.paused", {"child_task_id": child.id, "status": "paused"})
    ctx.conn.execute("UPDATE tasks SET status='paused' WHERE id IN (?,?)", (parent, child.id))
    return child.id, aid


def test_the_question_of_a_child_task_is_shown_and_can_be_answered(bot, monkeypatch):
    parent = bot.handle_update(message(uid=1))["task_id"]
    child, aid = _child_asks(bot.ctx, parent)
    bot._ask(parent, aid)
    assert "write_file" in bot.tx.sent[-1]["text"] and "work/c.txt" in bot.tx.sent[-1]["text"]
    assert bot.resend_pending() == [aid], "asked again after a restart"
    ran = []
    monkeypatch.setattr(bot, "run", ran.append)
    assert bot.handle_update(callback(aid))["action"] == "approve"
    assert ran == [parent], "the parent goes on, and takes its child with it"


def test_a_question_that_is_already_answered_is_not_asked_with_an_empty_text(bot):
    tid = bot.handle_update(message(uid=1))["task_id"]
    before = len(bot.tx.sent)
    bot._ask(tid, "a_gone")
    assert len(bot.tx.sent) == before


def test_an_update_that_cannot_be_handled_is_told(bot, monkeypatch):
    monkeypatch.setattr(telegram, "create_task", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    bot.tx.updates = [message(uid=1), message(sender="999", uid=2)]
    assert [g["action"] for g in bot.poll_once()] == ["error", "dropped"]
    assert [t for t in told(bot.ctx) if "disk full" in t]


def test_a_corrected_child_task_is_run_itself_not_its_parent(bot):
    from agent.kernel.tasks import steer

    tid = bot.handle_update(message(uid=1))["task_id"]
    child = steer(bot.ctx.conn, bot.ctx.log, tid, "only one line").id
    assert bot._owner(child) == child and str(bot._chat(child)) == "7000"




def test_the_notifications_command_shows_a_telegram_trouble(bot):
    from io import StringIO
    from types import SimpleNamespace

    from rich.console import Console

    from agent.schedule import cmd_notifications

    bot._trouble("Telegram is not read: no route")
    out = Console(file=StringIO(), width=200)
    cmd_notifications(bot.ctx, SimpleNamespace(all=False, seen=False), out)
    assert "Telegram is not read: no route" in out.file.getvalue()


def test_a_parked_run_names_the_question_of_its_child(bot):
    from agent.schedule import notifications, notify_parked

    parent = bot.handle_update(message(uid=1))["task_id"]
    _, aid = _child_asks(bot.ctx, parent)
    notify_parked(bot.ctx, parent, aid)
    d = next(n["detail"] for n in notifications(bot.ctx.conn) if n["kind"] == "parked")
    assert d["tool"] == "write_file" and "work/c.txt" in d["preview"]


def sends(kind, value, uid=1, **more):
    u = message(uid=uid)
    del u["message"]["text"]
    u["message"].update({kind: value}, **more)
    return u


UNREAD = [("photo", [{"file_id": "p"}], "picture"), ("voice", {"file_id": "v"}, "voice message"), ("document", {"file_id": "d"}, "file"),
          ("video", {"file_id": "d"}, "video"), ("sticker", {"file_id": "s"}, "sticker"), ("location", {"latitude": 1}, "location"),
          ("something_new", {"file_id": "n"}, "message")]


@pytest.mark.parametrize("kind, value, name", UNREAD)
def test_a_message_the_bot_cannot_read_is_answered(bot, kind, value, name):
    assert bot.handle_update(sends(kind, value))["action"] == "ignored"
    [m] = bot.tx.sent
    assert name in m["text"] and "not read" in m["text"] and "text" in m["text"]


@pytest.mark.parametrize("kind, value, name", UNREAD[:4])
def test_a_caption_is_the_task_and_the_sender_is_told_that_the_rest_was_not_read(bot, kind, value, name):
    tid = bot.handle_update(sends(kind, value, caption="sort the invoices"))["task_id"]
    assert load_task(bot.ctx.conn, tid).contract.goal == "sort the invoices"
    [m] = bot.tx.sent
    assert tid in m["text"] and name in m["text"] and "not read" in m["text"]


def test_an_album_is_answered_once(bot):
    for uid in (1, 2, 3):
        bot.handle_update(sends("photo", [{"file_id": "p"}], uid=uid, media_group_id="g1"))
    assert len(bot.tx.sent) == 1
    bot.handle_update(sends("photo", [{"file_id": "p"}], uid=4, media_group_id="g2"))
    assert len(bot.tx.sent) == 2


def test_the_rest_of_an_album_with_a_caption_gets_no_answer_of_its_own(bot):
    bot.handle_update(sends("photo", [{"file_id": "p"}], media_group_id="g1", caption="sort them"))
    bot.handle_update(sends("photo", [{"file_id": "p"}], uid=2, media_group_id="g1"))
    assert len(bot.tx.sent) == 1


def test_a_stranger_or_a_note_of_the_chat_itself_gets_no_answer(bot):
    u = sends("photo", [{"file_id": "p"}])
    u["message"]["from"]["id"] = 999
    assert bot.handle_update(u)["action"] == "dropped"
    assert bot.handle_update(sends("new_chat_members", [{"id": 5}]))["action"] == "ignored"
    assert bot.handle_update(sends("pinned_message", {"message_id": 5}))["action"] == "ignored"
    assert bot.tx.sent == []


def _left_running(bot, n=1):
    ids = [bot.handle_update(message(text=f"task {i}", uid=i))["task_id"] for i in range(1, n + 1)]
    for tid in ids:
        set_status(bot.ctx.conn, bot.ctx.log, load_task(bot.ctx.conn, tid), TaskStatus.RUNNING)
    return ids


def test_tasks_that_ran_when_the_bot_stopped_are_taken_up_again_once_and_the_queue_is_free(bot):
    ids = _left_running(bot, bot.cfg.max_queue)
    again = TelegramBot(bot.ctx, FakeTransport())
    assert serve(again, lambda: all(said(again, f"{t} done") for t in ids)), "nobody took them up"
    for t in ids:
        assert len([x for x in told(bot.ctx) if "being tried again, retry 1 of" in x]) == len(ids)
        assert len([m for m in again.tx.sent if m["text"].startswith(f"{t} done")]) == 1
    assert again.handle_update(message(text="new", uid=99))["action"] == "created"


def test_the_model_is_told_that_the_program_stopped_in_the_last_run(bot):
    _left_running(bot)
    seen = []
    bot.ctx.backends["cloud"]._responder = lambda prefix, tail: seen.append(tail) or '<final>{"answer": "ok"}</final>'
    TelegramBot(bot.ctx, FakeTransport()).drain_once()
    assert seen and "the program stopped before the task ended" in seen[0]


def test_a_task_that_another_program_still_runs_is_left_alone(bot, monkeypatch):
    [tid] = _left_running(bot)
    monkeypatch.setattr(retries, "MAX_WAIT_S", 0)
    again = TelegramBot(bot.ctx, FakeTransport())
    with task_lock(bot.ctx, tid):
        again.drain_once()
        again.drain_once()
        assert load_task(bot.ctx.conn, tid).status.value == "running"
        assert again.tx.sent == [] and told(bot.ctx) == []
        set_status(bot.ctx.conn, bot.ctx.log, load_task(bot.ctx.conn, tid), TaskStatus.FAILED, "max_steps")
    again.drain_once()
    assert load_task(bot.ctx.conn, tid).status.value == "failed", "the other program ended it, so it is not run again"
    assert [m["text"].split()[:2] for m in again.tx.sent] == [[tid, "max_steps"]] and told(bot.ctx) == []


def test_a_task_that_used_its_retries_ends_and_the_sender_hears_it(bot):
    [tid] = _left_running(bot)
    bot.ctx.config.limits.max_retries = 0
    again = TelegramBot(bot.ctx, FakeTransport())
    again.drain_once()
    assert load_task(bot.ctx.conn, tid).status.value == "failed" and again._waiting() == []
    [m] = again.tx.sent
    assert tid in m["text"] and "limits.max_retries" in m["text"]


def test_a_left_task_that_cannot_start_is_given_up_after_the_retries(bot, monkeypatch):
    [tid] = _left_running(bot)
    monkeypatch.setattr(telegram, "run_task", lambda *a, **k: (_ for _ in ()).throw(OSError("the lock folder is gone")))
    again = TelegramBot(bot.ctx, FakeTransport())
    assert serve(again, lambda: said(again, "failed") and load_task(bot.ctx.conn, tid).status.value == "failed")
    assert len([m for m in again.tx.sent if "lock folder" in m["text"]]) == 1


def test_a_delegated_part_is_never_taken_up_without_its_parent(bot):
    [tid] = _left_running(bot)
    child = create_task(bot.ctx.conn, bot.ctx.log, TaskContract(goal="part", artifact_scope=["work"]), Budget(usd=0.1, seconds=60),
                        parent_id=tid)
    bot.ctx.log.append(tid, "delegation.opened", {"child_task_id": child.id})
    set_status(bot.ctx.conn, bot.ctx.log, child, TaskStatus.RUNNING)
    again = TelegramBot(bot.ctx, FakeTransport())
    assert again.drain_once() == tid and again.drain_once() is None


def test_an_answer_that_was_not_sent_before_the_stop_is_sent_at_the_next_start(bot):
    # a stop between the sending and its record sends the answer a second time: twice is better than never
    tid = bot.handle_update(message(uid=1))["task_id"]
    bot.ctx.backends["cloud"].queue('<final>{"answer": "forty-two"}</final>')
    bot.tx.send_message = lambda *a, **k: (_ for _ in ()).throw(TransportError("no route"))
    bot.run(tid)
    assert load_task(bot.ctx.conn, tid).status.value == "done"
    second = TelegramBot(bot.ctx, FakeTransport())
    assert serve(second, lambda: said(second, "forty-two")) and second.tx.sent[0]["text"].startswith(f"{tid} done")
    third = TelegramBot(bot.ctx, FakeTransport())
    serve(third, lambda: False, timeout=1)
    assert len(second.tx.sent) == 1 and third.tx.sent == [], "sent once"


def test_an_answer_that_was_sent_or_is_older_than_the_record_is_not_sent_again(bot):
    tid = bot.handle_update(message(uid=1))["task_id"]
    bot.run(tid)
    old = bot.handle_update(message(uid=2))["task_id"]
    set_status(bot.ctx.conn, bot.ctx.log, load_task(bot.ctx.conn, old), TaskStatus.DONE, "done")
    again = TelegramBot(bot.ctx, FakeTransport())
    serve(again, lambda: False, timeout=1)
    assert said(bot, f"{tid} done") and again.tx.sent == []
