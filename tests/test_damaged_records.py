from __future__ import annotations

import json
import sqlite3

import pytest

from agent.control import panels
from agent.execute.loop import run_task
from agent.kernel.events import EventLog, canonical, sha256_hex
from agent.kernel.integrity import IntegrityError, checkpoint, critical, resume, verify_all
from agent.kernel.removal import Refused, remove_tasks
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus

DAMAGE = {
    "not JSON": "payload_json = 'broken'",
    "empty": "payload_json = ''",
    "cut short": "payload_json = substr(payload_json, 1, length(payload_json) - 1)",
    "not text": "payload_json = CAST(payload_json AS BLOB)",
    "a type that is not text": "type = CAST(type AS BLOB)",
    "a link that is not text": "prev_hash = CAST(prev_hash AS BLOB)",
    "a hash that is not text": "hash = CAST(hash AS BLOB)",
    "bytes that are not UTF-8": "payload_json = CAST(x'7bff7d' AS TEXT)",
    "a type that is not UTF-8": "type = CAST(x'ff' AS TEXT)",
    "a link that is not UTF-8": "prev_hash = CAST(x'ff' AS TEXT)",
    "a hash that is not UTF-8": "hash = CAST(x'ff' AS TEXT)",
}
SAME_MEANING = {
    "a second value under one name": '{"approval_id":"EVIL","approval_id":"a1","tool":"x"}',
    "spaces": '{"approval_id": "a1", "tool": "x"}',
    "another order": '{"tool":"x","approval_id":"a1"}',
    "letters as they are": '{"approval_id":"a1","tool":"Ω"}',
    "an escape": '{"approval_id":"\\u00611","tool":"x"}',
}


def new_task(ctx, goal="g"):
    return create_task(ctx.conn, ctx.log, TaskContract(goal=goal, success_criterion="always_pass", artifact_scope=["work"]),
                       Budget(usd=1, seconds=60))


def damage(ctx, task_id, change, seq=1):
    ctx.conn.execute(f"UPDATE events SET {change} WHERE task_id=? AND seq=?", (task_id, seq))


@pytest.fixture
def two(ctx, workspace):
    first, second = sorted((new_task(ctx), new_task(ctx)), key=lambda t: t.id)
    for t in (first, second):
        for n in range(3):
            ctx.log.append(t.id, "human.approved", {"approval_id": "a1", "tool": "x"})
        checkpoint(ctx.log, ctx.anchor, t.id)
    return first, second


@pytest.mark.parametrize("change", DAMAGE.values(), ids=DAMAGE)
def test_an_unreadable_record_is_a_break_and_hides_nothing_else(ctx, two, change):
    first, second = two
    damage(ctx, first.id, change, seq=2)
    damage(ctx, second.id, "payload_json = '{}'", seq=1)
    for found in (verify_all(ctx.conn, ctx.log, ctx.anchor), panels.integrity_findings(ctx)):
        assert [(f["task_id"], f["detail"]) for f in critical(found)] == [
            (first.id, "chain break at seq 2"), (second.id, "chain break at seq 1")]


@pytest.mark.parametrize("change", DAMAGE.values(), ids=DAMAGE)
@pytest.mark.parametrize("seq", [0, 1, 3])
def test_a_task_with_an_unreadable_record_is_stopped_when_it_starts(ctx, two, change, seq):
    task = two[0]
    damage(ctx, task.id, change, seq)
    with pytest.raises(IntegrityError, match=f"seq {seq}"):
        resume(ctx.conn, task.id, ctx.log, ctx.anchor)
    with pytest.raises(IntegrityError):
        run_task(ctx, task.id)
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED
    assert ctx.conn.execute("SELECT json_extract(payload_json, '$.reason') FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 1",
                            (task.id,)).fetchone()[0] == "integrity_halt"


@pytest.mark.parametrize("number", ["CAST(CAST(seq AS TEXT) AS BLOB)", "'x'", "seq + 0.5"])
@pytest.mark.parametrize("seq", [0, 1, 3])
def test_a_record_whose_number_is_not_a_whole_number_is_a_break(ctx, two, number, seq):
    task = two[0]
    damage(ctx, task.id, f"seq = {number}", seq)
    assert [f["task_id"] for f in critical(verify_all(ctx.conn, ctx.log, ctx.anchor))] == [task.id]
    if seq == 3:
        assert ctx.log.verify(task.id) == (False, 3)
    with pytest.raises(IntegrityError):
        run_task(ctx, task.id)
    assert load_task(ctx.conn, task.id).status == TaskStatus.FAILED


@pytest.mark.parametrize("seq", [0, 1, 3])
def test_a_record_that_no_longer_names_its_task_as_text_is_found(ctx, two, seq):
    other = sqlite3.connect(ctx.config.resolve_state(ctx.config.db_path), isolation_level=None)  # with no foreign keys
    other.execute("UPDATE events SET task_id=CAST(task_id AS BLOB) WHERE task_id=? AND seq=?", (two[0].id, seq))
    other.close()
    assert [f["task_id"] for f in critical(verify_all(ctx.conn, ctx.log, ctx.anchor))] == [two[0].id]


def test_a_new_unreadable_record_is_found_at_the_next_poll(ctx, two):
    assert critical(panels.integrity_findings(ctx)) == []
    ctx.log.append(two[0].id, "model.called", {})
    damage(ctx, two[0].id, "payload_json = 'broken'", seq=4)
    assert critical(panels.integrity_findings(ctx))[0]["detail"] == "chain break at seq 4"


def test_an_unreadable_record_is_a_break_even_if_its_hash_was_made_to_fit(ctx, two):
    log, tid = ctx.log, two[0].id
    prev = log.head(tid)
    h = sha256_hex(prev + f'{{"payload":broken,"seq":4,"task_id":"{tid}","type":"model.called"}}')
    ctx.conn.execute("INSERT INTO events(task_id, seq, type, payload_json, prev_hash, hash, created_at) "
                     "VALUES (?, 4, 'model.called', 'broken', ?, ?, 0)", (tid, prev, h))
    assert log.verify(tid) == (False, 4)


@pytest.mark.parametrize("change", ["payload_json = 'broken'", "payload_json = CAST(x'7bff7d' AS TEXT)"])
def test_reading_a_damaged_record_says_what_is_wrong(ctx, two, change):
    tid = two[0].id
    damage(ctx, tid, change)
    for read in (lambda: ctx.log.events(tid), lambda: ctx.log.last(tid, "human.approved", match={"approval_id": "nobody"}),
                 lambda: ctx.log.has(tid, match={"approval_id": "nobody"})):
        with pytest.raises(IntegrityError, match="damaged"):
            read()


def test_a_damaged_record_is_kept_as_evidence(ctx, two):
    damage(ctx, two[0].id, "payload_json = 'broken'")
    with pytest.raises(Refused, match="evidence"):
        remove_tasks(ctx, [two[0].id])
    assert load_task(ctx.conn, two[0].id)


@pytest.mark.parametrize("text", SAME_MEANING.values(), ids=SAME_MEANING)
def test_a_record_must_be_the_very_text_that_was_written(ctx, two, text):
    seq = ctx.log.count(two[0].id)
    ctx.log.append(two[0].id, "human.approved", json.loads(text))
    assert ctx.log.verify(two[0].id) == (True, None)
    ctx.conn.execute("UPDATE events SET payload_json=? WHERE task_id=? AND seq=?", (text, two[0].id, seq))
    assert ctx.log.verify(two[0].id) == (False, seq)
    assert critical(verify_all(ctx.conn, ctx.log, ctx.anchor))[0]["detail"] == f"chain break at seq {seq}"


ODD = [{}, {"text": "Βουκεφάλας 🐴 \ud83d \x00 \" \\ \u2028"}, {"n": [0.1, 1e22, 1e-7, -0.0, 10**30, float("inf")]},
       {"b": {"z": None, "a": [True, {"y": 1, "x": 2}]}, "a": 1}, {"path": object}, {"steps": {9: "a", 10: "b"}}]


def test_records_of_every_shape_verify(ctx, task):
    for payload in ODD:
        ctx.log.append(task.id, "model.called", payload)
    assert ctx.log.verify(task.id) == (True, None)


def test_a_record_written_by_an_older_version_verifies(ctx, task):
    # how every version so far has written: the hash is over the canonical form of the whole record
    for payload in ODD[:-1]:
        seq, prev = ctx.log.count(task.id), ctx.log.head(task.id)
        body = canonical({"task_id": task.id, "seq": seq, "type": "model.called", "payload": payload})
        ctx.conn.execute("INSERT INTO events(task_id, seq, type, payload_json, prev_hash, hash, created_at) VALUES (?,?,?,?,?,?,0)",
                         (task.id, seq, "model.called", canonical(payload), prev, sha256_hex(prev + body)))
    assert ctx.log.verify(task.id) == (True, None)


def during_the_sweep(monkeypatch, task_id, act):
    real, done = EventLog.verify_from, []

    def verify_from(self, tid, known):
        if tid == task_id and not done:
            done.append(1)
            act()
        return real(self, tid, known)

    monkeypatch.setattr(EventLog, "verify_from", verify_from)


def erase(ctx, task_id):
    ctx.conn.execute("DELETE FROM events WHERE task_id=?", (task_id,))
    ctx.conn.execute("DELETE FROM search_index WHERE task_id=?", (task_id,))
    ctx.conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))


def test_a_task_deleted_on_purpose_during_a_check_is_no_alarm(ctx, two, monkeypatch):
    first, second = two
    during_the_sweep(monkeypatch, first.id, lambda: remove_tasks(ctx, [second.id]))
    found = verify_all(ctx.conn, ctx.log, ctx.anchor)
    assert critical(found) == []
    assert [f["task_id"] for f in found if "removed on purpose" in f["detail"]] == [second.id]
    assert critical(verify_all(ctx.conn, ctx.log, ctx.anchor)) == []


@pytest.mark.parametrize("anchored", [True, False])
def test_a_task_that_vanished_during_a_check_is_reported_at_once(ctx, two, monkeypatch, anchored):
    victim = two[1] if anchored else new_task(ctx)
    first = min([*two, victim], key=lambda t: t.id)
    if first.id == victim.id:
        during_the_sweep(monkeypatch, victim.id, lambda: erase(ctx, victim.id))
    else:
        during_the_sweep(monkeypatch, first.id, lambda: erase(ctx, victim.id))
    found = critical(verify_all(ctx.conn, ctx.log, ctx.anchor))
    assert [f["task_id"] for f in found] == [victim.id]
    assert ("deleted after it was checkpointed" if anchored else "disappeared during this check") in found[0]["detail"]


def test_a_task_made_while_a_check_begins_is_no_alarm(ctx, two, monkeypatch):
    real = ctx.anchor.all_tasks

    def all_tasks():
        checkpoint(ctx.log, ctx.anchor, new_task(ctx).id)
        return real()

    monkeypatch.setattr(ctx.anchor, "all_tasks", all_tasks)
    assert critical(verify_all(ctx.conn, ctx.log, ctx.anchor)) == []


def test_a_rewritten_history_of_a_task_that_is_there_is_still_reported(ctx, two):
    ctx.conn.execute("DELETE FROM events WHERE task_id=? AND seq=3", (two[0].id,))
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, two[0].id), TaskStatus.DONE)
    assert "GONE" in critical(verify_all(ctx.conn, ctx.log, ctx.anchor))[0]["detail"]
