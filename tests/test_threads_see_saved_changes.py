from __future__ import annotations

import sqlite3
import threading

import pytest

from agent.kernel.asks import answers, ask, decide
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus


def _in_thread(work):
    got = []
    t = threading.Thread(target=lambda: got.append(work()))
    t.start()
    t.join(30)
    return got[0]


def _new(ctx, goal="g"):
    return create_task(ctx.conn, ctx.log, TaskContract(goal=goal), Budget(usd=1, seconds=1))


def test_a_saved_change_is_seen_while_another_thread_is_reading(ctx):
    t = _new(ctx)
    _new(ctx)
    reading, go_on = threading.Event(), threading.Event()

    def read():
        cur = ctx.conn.execute("SELECT * FROM events")
        cur.fetchone()
        reading.set()
        go_on.wait(30)
        cur.close()

    reader = threading.Thread(target=read)
    reader.start()
    assert reading.wait(30)
    try:
        set_status(ctx.conn, ctx.log, t, TaskStatus.RUNNING)
        aid = ask(ctx.conn, t.id, "x", {}, "p", "r")
        decide(ctx.conn, aid, True, "me")
        assert load_task(ctx.conn, t.id).status == TaskStatus.RUNNING
        assert len(answers(ctx.conn, t.id)) == 1
        assert load_task(ctx.conn, _new(ctx).id).status == TaskStatus.PENDING
        assert _in_thread(lambda: load_task(ctx.conn, t.id).status) == TaskStatus.RUNNING
    finally:
        go_on.set()
        reader.join(30)


def test_a_transaction_of_one_thread_does_not_take_in_the_writes_of_another(ctx):
    ctx.conn.execute("CREATE TABLE x(a)")
    ctx.conn.execute("BEGIN")
    assert _in_thread(lambda: ctx.conn.in_transaction) is False
    assert _in_thread(lambda: ctx.conn.execute("SELECT COUNT(*) FROM x").fetchone()[0]) == 0
    ctx.conn.execute("INSERT INTO x VALUES (1)")
    assert _in_thread(lambda: ctx.conn.execute("SELECT COUNT(*) FROM x").fetchone()[0]) == 0
    ctx.conn.execute("COMMIT")
    assert _in_thread(lambda: ctx.conn.execute("SELECT COUNT(*) FROM x").fetchone()[0]) == 1


def test_a_change_from_any_thread_is_noticed_by_the_integrity_check(ctx):
    seen = {ctx.conn.version()}
    for work in (lambda: _new(ctx), lambda: _in_thread(lambda: _new(ctx).id), lambda: ctx.conn.execute("CREATE TABLE y(a)")):
        work()
        assert _in_thread(ctx.conn.version) == ctx.conn.version()
        assert ctx.conn.version() not in seen
        seen.add(ctx.conn.version())


def test_closing_closes_what_every_thread_opened(ctx, tmp_path):
    from agent.kernel.db import open_db

    conn = open_db(tmp_path / "b.db")
    opened, end, after = threading.Event(), threading.Event(), []

    def work():
        conn.execute("SELECT 1").fetchone()
        opened.set()
        end.wait(30)
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError as e:
            after.append(str(e))

    t = threading.Thread(target=work)
    t.start()
    assert opened.wait(30)
    conn.close()
    end.set()
    t.join(30)
    assert after == ["Cannot operate on a closed database."]
    with pytest.raises(sqlite3.ProgrammingError):
        _raise(conn)
    (tmp_path / "b.db").unlink()


def _raise(conn):
    got = []

    def work():
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError as e:
            got.append(e)

    t = threading.Thread(target=work)
    t.start()
    t.join(30)
    raise got[0]


def test_a_change_is_noticed_while_the_thread_that_opened_the_database_reads(ctx):
    _new(ctx)
    _new(ctx)
    cur = ctx.conn.execute("SELECT * FROM events")
    cur.fetchone()
    before = _in_thread(ctx.conn.version)
    _in_thread(lambda: _new(ctx).id)
    assert _in_thread(ctx.conn.version) != before
    cur.close()


def test_a_later_thread_does_not_get_the_connection_of_one_that_ended(tmp_path):
    from agent.kernel import db

    def opened():
        conn = db.open_db(tmp_path / "c.db")
        conn.execute("BEGIN")
        return conn

    conn = _in_thread(opened)
    assert not any(_in_thread(lambda: conn.in_transaction) for _ in range(100))  # Linux gives a number again at once
    conn.close()
