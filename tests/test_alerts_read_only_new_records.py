from __future__ import annotations

import sqlite3
import time

import pytest

from agent.control import panels
from agent.kernel import events
from agent.kernel.integrity import checkpoint, critical


@pytest.fixture
def checked(ctx, task, monkeypatch):
    for n in range(300):
        ctx.log.append(task.id, "model.called", {"n": n})
    checkpoint(ctx.log, ctx.anchor, task.id)
    n, real = [0], events.sha256_hex

    def count(s):
        n[0] += 1
        return real(s)

    assert panels.integrity_findings(ctx) == []
    monkeypatch.setattr(events, "sha256_hex", count)
    return n


def test_a_poll_during_a_run_checks_only_the_new_records(ctx, task, checked):
    ctx.log.append(task.id, "model.called", {})
    checked[0] = 0
    assert critical(panels.integrity_findings(ctx)) == []
    assert checked[0] == 1, f"{checked[0]} records were read again for one new record"


def test_a_new_record_that_does_not_fit_is_found_at_the_next_poll(ctx, task, checked):
    ctx.log.append(task.id, "model.called", {"n": "true"})
    ctx.conn.execute("UPDATE events SET payload_json='{}' WHERE task_id=? AND seq=(SELECT MAX(seq) FROM events)", (task.id,))
    for _ in range(2):
        assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]
        ctx.log.append(task.id, "model.called", {})


def test_a_record_removed_from_the_end_is_found_at_the_next_poll(ctx, task, checked):
    ctx.conn.execute("DELETE FROM events WHERE task_id=? AND seq=(SELECT MAX(seq) FROM events)", (task.id,))
    assert "GONE" in critical(panels.integrity_findings(ctx))[0]["detail"]


OLDER = "WHERE task_id=? AND seq=5"


COLUMNS = "task_id, seq, type, payload_json, prev_hash, hash, created_at"
SWAPPED = "task_id, seq, type, '{}', prev_hash, hash, created_at FROM events "


@pytest.mark.parametrize("how", ["UPDATE events SET payload_json='{}' " + OLDER, "DELETE FROM events " + OLDER,
                                 f"INSERT OR REPLACE INTO events({COLUMNS}) SELECT {SWAPPED}" + OLDER,
                                 f"REPLACE INTO events(id, {COLUMNS}) SELECT id, {SWAPPED}" + OLDER])
@pytest.mark.parametrize("own", [True, False])
def test_a_change_in_an_older_record_is_found_at_the_next_poll(ctx, task, checked, how, own):
    conn = ctx.conn if own else sqlite3.connect(ctx.config.resolve_state(ctx.config.db_path), isolation_level=None)
    conn.execute(how, (task.id,))
    assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]


def test_a_change_made_after_the_counter_was_taken_away_is_found_too(ctx, task, checked):
    ctx.conn.execute("DROP TRIGGER trg_event_edited")
    ctx.conn.execute("UPDATE events SET payload_json='{}' " + OLDER, (task.id,))
    assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]


@pytest.mark.parametrize("back", ["DELETE FROM event_edits", "UPDATE event_edits SET n = 0", "UPDATE event_edits SET id = 2",
                                  "INSERT OR REPLACE INTO event_edits(id, n) VALUES (1, 0)"])
def test_the_counter_cannot_be_turned_back(ctx, task, checked, back):
    ctx.conn.execute("UPDATE events SET payload_json='{}' " + OLDER, (task.id,))
    try:
        ctx.conn.execute(back)
    except sqlite3.DatabaseError:
        pass
    assert ctx.conn.execute("SELECT id, n FROM event_edits").fetchall() == [(1, 1)]
    assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]


def test_a_change_that_leaves_no_trace_is_found_by_the_integrity_page_and_the_next_full_reading(ctx, task, checked):
    was = ctx.conn.execute("PRAGMA schema_version").fetchone()[0]
    ctx.conn.execute("DROP TRIGGER trg_event_edited")
    ctx.conn.execute("UPDATE events SET payload_json='{}' " + OLDER, (task.id,))
    ctx.conn.execute(f"PRAGMA schema_version = {was}")
    ctx._integrity_sweep = (*ctx._integrity_sweep[:2], 0.0, *ctx._integrity_sweep[3:])
    assert critical(panels.integrity_findings(ctx))
    assert critical(panels.integrity(ctx)["findings"])


def test_a_long_history_is_read_again_less_often(ctx, task, monkeypatch):
    from agent.kernel import integrity

    monkeypatch.setattr(integrity, "verify_all", lambda *a, **k: time.sleep(0.2) or [])
    monkeypatch.setattr(panels, "SWEEP_MAX_AGE_S", 0.0)
    began = time.monotonic()
    panels.integrity_findings(ctx)
    assert ctx._integrity_sweep[2] - began >= 0.18 / panels.SWEEP_SHARE  # a sleep can end a little early on Windows


def test_a_database_from_before_the_counter_counts_once_it_is_upgraded(tmp_path):
    from agent.kernel.db import open_db
    from agent.kernel.events import EventLog

    old = open_db(tmp_path / "old.db")
    old.execute("INSERT INTO tasks(id, contract_json, status, budget_json, created_at, updated_at) VALUES ('t','{}','done','{}',0,0)")
    for n in range(3):
        EventLog(old).append("t", "model.called", {"n": n})
    for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_event_%'").fetchall():
        old.execute(f"DROP TRIGGER {name}")
    old.execute("DROP TABLE event_edits")
    old.close()
    new = open_db(tmp_path / "old.db")
    assert EventLog(new).verify("t")[0]
    for n, change in enumerate(("UPDATE events SET payload_json='{}' WHERE seq=0", "DELETE FROM events WHERE seq=1",
                                f"REPLACE INTO events({COLUMNS}) SELECT {SWAPPED} WHERE seq=2"), 1):
        new.execute(change)
        assert new.execute("SELECT n FROM event_edits").fetchone() == (n,), change
    new.close()


@pytest.fixture
def work(monkeypatch):
    from pathlib import Path

    from agent.kernel import db

    n, execute, read_text = {"queries": 0, "anchor": 0}, db._Cursor.execute, Path.read_text

    def counted(self, *a):
        n["queries"] += 1
        return execute(self, *a)

    def read(self, *a, **k):
        n["anchor"] += self.name == "chain.anchor"
        return read_text(self, *a, **k)

    monkeypatch.setattr(db._Cursor, "execute", counted)
    monkeypatch.setattr(Path, "read_text", read)
    return n


def more_tasks(ctx, n):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    made = [create_task(ctx.conn, ctx.log, TaskContract(goal="g"), Budget(usd=1, seconds=60)) for _ in range(n)]
    for t in made:
        checkpoint(ctx.log, ctx.anchor, t.id)
    return made


def poll_cost(ctx, task, work):
    panels.integrity_findings(ctx)
    ctx.log.append(task.id, "model.called", {})
    work.update(queries=0, anchor=0)
    assert critical(panels.integrity_findings(ctx)) == []
    return dict(work)


def test_a_poll_after_a_new_record_costs_the_same_with_many_tasks(ctx, task, work):
    few = poll_cost(ctx, task, work)
    more_tasks(ctx, 40)
    assert poll_cost(ctx, task, work) == few


def test_a_poll_costs_the_same_after_many_deletions(ctx, task, work):
    from agent.kernel.removal import remove_tasks

    remove_tasks(ctx, [more_tasks(ctx, 1)[0].id])
    few = poll_cost(ctx, task, work)
    remove_tasks(ctx, [t.id for t in more_tasks(ctx, 25)])
    assert poll_cost(ctx, task, work) == few
    assert sum("removed on purpose" in f["detail"] for f in panels.integrity_findings(ctx)) == 26


LAST = "WHERE task_id=:t AND seq=(SELECT MAX(seq) FROM events WHERE task_id=:t)"


@pytest.mark.parametrize("change", [
    "UPDATE events SET hash='" + "b" * 64 + "' " + LAST,
    "UPDATE events SET hash=CAST(hash AS BLOB) " + LAST,
    "UPDATE events SET hash=CAST(x'ff' AS TEXT) " + LAST,
    "UPDATE events SET seq=seq+1 " + LAST,
    "UPDATE events SET seq='x' " + LAST,
    "UPDATE events SET seq=seq+0.5 " + LAST,
    "DELETE FROM events " + LAST,
    "DELETE FROM events WHERE task_id=:t",
    f"INSERT INTO events({COLUMNS}) SELECT task_id, seq+1, type, payload_json, prev_hash, hash, created_at FROM events " + LAST,
    f"INSERT INTO events({COLUMNS}) SELECT task_id, 'x', type, payload_json, prev_hash, hash, created_at FROM events " + LAST])
def test_a_quiet_task_that_another_program_changed_is_found_between_two_full_readings(ctx, task, change):
    from agent.kernel.integrity import verify_all

    quiet, seen = more_tasks(ctx, 1)[0], {}
    ctx.log.append(quiet.id, "model.called", {})
    checkpoint(ctx.log, ctx.anchor, quiet.id)
    assert verify_all(ctx.conn, ctx.log, ctx.anchor, seen=seen) == []
    other = sqlite3.connect(ctx.config.resolve_state(ctx.config.db_path), isolation_level=None)
    other.execute(change, {"t": quiet.id})
    other.close()
    ctx.log.append(task.id, "model.called", {})
    assert [f["task_id"] for f in critical(verify_all(ctx.conn, ctx.log, ctx.anchor, seen=seen))] == [quiet.id]


def test_a_quiet_task_whose_anchor_line_changed_is_found_between_two_full_readings(ctx, task):
    from agent.kernel.integrity import verify_all

    quiet, seen = more_tasks(ctx, 1)[0], {}
    assert verify_all(ctx.conn, ctx.log, ctx.anchor, seen=seen) == []
    ctx.anchor.record(quiet.id, "c" * 64)
    assert "GONE" in critical(verify_all(ctx.conn, ctx.log, ctx.anchor, seen=seen))[0]["detail"]
