from __future__ import annotations

import pytest


@pytest.fixture
def other(ctx):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    return create_task(ctx.conn, ctx.log, TaskContract(goal="other", artifact_scope=["work"]),
                       Budget(usd=1.0, seconds=600)).id


@pytest.fixture
def log(ctx, task, other):
    log = ctx.log
    log.append(task.id, "tool.receipt", {"key": "a", "ok": True, "changed": False})
    log.append(task.id, "verify.failed", {"verifier": "judge"})
    log.append(task.id, "tool.receipt", {"key": "b", "ok": False, "changed": True})
    log.append(task.id, "verify.passed", {"verifier": "tests"})
    log.append(other, "tool.receipt", {"key": "c", "ok": True})
    return log


def test_first_is_the_earliest_event_of_a_kind(log, task):
    e = log.first(task.id, "tool.receipt")
    assert e["type"] == "tool.receipt" and e["payload"]["key"] == "a"
    assert set(e) == {"seq", "type", "payload", "created_at"}


def test_last_is_the_newest_event_of_any_named_kind(log, task):
    assert log.last(task.id, "verify.passed", "verify.failed")["type"] == "verify.passed"
    assert log.last(task.id, "tool.receipt")["payload"]["key"] == "b"


def test_first_and_last_are_none_when_nothing_matches(log, task):
    assert log.first(task.id, "pr.opened") is None
    assert log.last("nobody", "tool.receipt") is None


def test_a_payload_match_narrows_the_search(log, task):
    assert log.last(task.id, "verify.passed", "verify.failed", match={"verifier": "judge"})["type"] == "verify.failed"
    assert log.first(task.id, "tool.receipt", match={"key": "b"})["payload"]["ok"] is False
    assert log.first(task.id, "tool.receipt", match={"ok": True})["payload"]["key"] == "a"
    assert log.first(task.id, "tool.receipt", match={"key": "zzz"}) is None


def test_since_skips_events_at_or_before_a_seq(log, task):
    a = log.first(task.id, "tool.receipt")
    assert log.first(task.id, "tool.receipt", since=a["seq"])["payload"]["key"] == "b"
    assert not log.has(task.id, "tool.receipt", since=log.last(task.id, "tool.receipt")["seq"])


def test_has_answers_whether_an_event_exists(log, task, other):
    assert log.has(task.id, "verify.failed")
    assert not log.has(task.id, "pr.opened")
    assert log.has(task.id, "tool.receipt", match={"changed": True})
    assert not log.has(other, "tool.receipt", match={"changed": True})


def test_count_counts_events_of_the_named_kinds(log, task, other):
    assert log.count(task.id, "tool.receipt") == 2
    assert log.count(task.id, "verify.passed", "verify.failed") == 2
    assert log.count(task.id, "pr.opened") == 0
    assert log.count(other, "tool.receipt") == 1
    assert log.count(task.id) == 5


def test_events_filters_by_kind_and_payload_in_seq_order(log, task):
    assert [e["payload"]["key"] for e in log.events(task.id, "tool.receipt")] == ["a", "b"]
    assert [e["type"] for e in log.events(task.id, "verify.passed", "verify.failed")] == ["verify.failed", "verify.passed"]
    assert [e["payload"]["key"] for e in log.events(task.id, "tool.receipt", match={"ok": True})] == ["a"]
    everything = log.events(task.id)
    assert everything[0]["type"] == "task.created" and len(everything) == 5


def test_select_is_the_escape_hatch_for_any_other_read(log, task, other):
    rows = log.select("task_id, COUNT(*)", "WHERE type=? GROUP BY task_id ORDER BY task_id", ("tool.receipt",))
    assert rows == sorted([(other, 1), (task.id, 2)])
    assert log.select("COUNT(*) AS n", "e WHERE e.task_id=?", (task.id,)) == [(5,)]


def test_delete_drops_every_event_of_the_named_tasks(log, task, other):
    log.delete_removed_tasks([task.id])
    assert log.events(task.id) == []
    assert log.count(other, "tool.receipt") == 1
