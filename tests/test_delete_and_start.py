from __future__ import annotations

import threading

import pytest

from agent.control import conversations
from agent.execute.loop import run_task
from agent.kernel.events import EventLog
from agent.kernel.integrity import critical, verify_all
from agent.kernel.removal import Refused, remove_tasks
from agent.kernel.tasks import create_task, load_task, set_status, steer
from agent.kernel.types import Budget, TaskContract, TaskStatus


def new_task(ctx):
    return create_task(ctx.conn, ctx.log, TaskContract(goal="g", success_criterion="always_pass", artifact_scope=["work"]),
                       Budget(usd=1, seconds=60))


def while_it_is_checked(monkeypatch, act):
    real, done = EventLog.verify_from, []

    def verify_from(self, task_id, known):
        out = real(self, task_id, known)
        if not done:
            done.append(1)
            act()
        return out

    monkeypatch.setattr(EventLog, "verify_from", verify_from)


def elsewhere(work):
    failed = []

    def run():
        try:
            work()
        except BaseException as e:  # noqa: BLE001
            failed.append(e)

    t = threading.Thread(target=run)
    t.start()
    t.join(60)
    assert not t.is_alive(), "another thread cannot write while a record is checked"
    assert failed == []


def test_a_task_that_starts_while_its_record_is_checked_is_not_deleted(ctx, task, monkeypatch):
    while_it_is_checked(monkeypatch, lambda: elsewhere(lambda: set_status(ctx.conn, ctx.log, load_task(ctx.conn, task.id),
                                                                         TaskStatus.RUNNING)))
    with pytest.raises(Refused, match="running or paused; stop them first") as e:
        remove_tasks(ctx, [task.id])
    assert e.value.status == 409
    assert load_task(ctx.conn, task.id).status == TaskStatus.RUNNING
    ctx.log.append(task.id, "model.called", {})
    assert ctx.log.verify(task.id)[0]
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    assert verify_all(ctx.conn, ctx.log, ctx.anchor) == [], "a refused deletion leaves no marker"
    assert remove_tasks(ctx, [task.id])["removed"] == [task.id]


def test_a_task_that_was_steered_while_its_record_is_checked_is_not_deleted(ctx, task, monkeypatch):
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    while_it_is_checked(monkeypatch, lambda: elsewhere(lambda: steer(ctx.conn, ctx.log, task.id, "more")))
    with pytest.raises(Refused, match="try again") as e:
        remove_tasks(ctx, [task.id])
    assert e.value.status == 409
    assert len(remove_tasks(ctx, [task.id])["removed"]) == 2


def test_a_conversation_that_got_a_task_while_it_is_deleted_stays(ctx, task, monkeypatch):
    cid = conversations.create(ctx.conn, "c")["id"]
    add = "INSERT INTO conversation_tasks(task_id, conversation_id, position) VALUES (?,?,?)"
    ctx.conn.execute(add, (task.id, cid, 0))
    late = new_task(ctx)
    while_it_is_checked(monkeypatch, lambda: elsewhere(lambda: ctx.conn.execute(add, (late.id, cid, 1))))
    with pytest.raises(Refused, match="try again"):
        remove_tasks(ctx, [task.id], conversation=cid)
    assert load_task(ctx.conn, task.id) and ctx.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1


def test_records_added_while_the_older_ones_are_checked_are_checked_too(ctx, task, monkeypatch):
    def spoil():
        ctx.log.append(task.id, "model.called", {"n": 1})
        ctx.conn.execute("UPDATE events SET payload_json='{}' WHERE task_id=? AND seq=1", (task.id,))

    while_it_is_checked(monkeypatch, spoil)
    with pytest.raises(Refused, match="evidence"):
        remove_tasks(ctx, [task.id])
    assert load_task(ctx.conn, task.id)


def test_a_task_deleted_as_it_starts_never_runs_and_says_why(ctx, task, monkeypatch):
    import agent.execute.loop.turn as turn

    real = turn.open_run

    def open_run(c, t):
        remove_tasks(c, [t.id])
        return real(c, t)

    monkeypatch.setattr(turn, "open_run", open_run)
    ctx.backends["cloud"].queue('<final>{"answer": "x"}</final>')
    with pytest.raises(KeyError, match="no such task"):
        run_task(ctx, task.id)
    assert ctx.conn.execute("SELECT COUNT(*) FROM events WHERE task_id=?", (task.id,)).fetchone()[0] == 0
    assert critical(verify_all(ctx.conn, ctx.log, ctx.anchor)) == []


def test_a_delete_and_a_start_at_the_same_moment_end_in_one_of_two_states(ctx, workspace):
    from agent.execute.loop.turn import open_run

    for _ in range(12):
        task, gate, said = new_task(ctx), threading.Barrier(2), {}

        def attempt(name, work, task=task, gate=gate, said=said):
            gate.wait(60)
            try:
                work(task)
                said[name] = None
            except Exception as e:  # noqa: BLE001
                said[name] = e

        threads = [threading.Thread(target=attempt, args=a) for a in
                   (("delete", lambda t: remove_tasks(ctx, [t.id])), ("start", lambda t: open_run(ctx, t)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        there = ctx.conn.execute("SELECT status FROM tasks WHERE id=?", (task.id,)).fetchone()
        if there is None:
            assert said["delete"] is None and "no such task" in str(said["start"]), said
        else:
            assert there[0] == "running" and said["start"] is None and "stop them first" in str(said["delete"]), said
            assert ctx.log.verify(task.id)[0]
        assert critical(verify_all(ctx.conn, ctx.log, ctx.anchor)) == []


def test_a_long_record_is_not_read_again_while_everyone_waits_for_the_deletion(ctx, task, monkeypatch):
    from agent.kernel import events

    for n in range(200):
        ctx.log.append(task.id, "model.called", {"n": n})
    set_status(ctx.conn, ctx.log, task, TaskStatus.DONE)
    read, real = [0], events.sha256_hex

    def count(s):
        read[0] += 1
        return real(s)

    monkeypatch.setattr(events, "sha256_hex", count)
    records = ctx.log.count(task.id)
    remove_tasks(ctx, [task.id])
    assert read[0] == records


def test_a_check_waits_for_a_deletion_that_is_going_on(ctx, task, monkeypatch):
    marked, looked, real = threading.Event(), threading.Event(), EventLog.delete_removed_tasks

    def delete(self, ids):
        marked.set()
        looked.wait(1)
        return real(self, ids)

    monkeypatch.setattr(EventLog, "delete_removed_tasks", delete)
    remover = threading.Thread(target=remove_tasks, args=(ctx, [task.id]))
    remover.start()
    assert marked.wait(60)
    found = verify_all(ctx.conn, ctx.log, ctx.anchor)
    looked.set()
    remover.join(60)
    assert not [f for f in found if "did not finish" in f["detail"]], found
    assert critical(found) == []
