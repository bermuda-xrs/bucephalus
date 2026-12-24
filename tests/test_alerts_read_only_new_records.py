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


@pytest.mark.parametrize("how", ["UPDATE events SET payload_json='{}' " + OLDER, "DELETE FROM events " + OLDER])
@pytest.mark.parametrize("own", [True, False])
def test_a_change_in_an_older_record_is_found_at_the_next_poll(ctx, task, checked, how, own):
    conn = ctx.conn if own else sqlite3.connect(ctx.config.resolve_state(ctx.config.db_path), isolation_level=None)
    conn.execute(how, (task.id,))
    assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]


def test_a_change_made_after_the_counter_was_taken_away_is_found_too(ctx, task, checked):
    ctx.conn.execute("DROP TRIGGER trg_event_edited")
    ctx.conn.execute("UPDATE events SET payload_json='{}' " + OLDER, (task.id,))
    assert "chain break" in critical(panels.integrity_findings(ctx))[0]["detail"]


def test_a_change_that_hides_from_the_counter_is_found_by_the_integrity_page_and_the_next_full_reading(ctx, task, checked, monkeypatch):
    ctx.conn.execute("UPDATE events SET payload_json='{}' " + OLDER, (task.id,))
    ctx.conn.execute("DELETE FROM event_edits")
    assert critical(panels.integrity(ctx)["findings"])
    ctx._integrity_sweep = (*ctx._integrity_sweep[:1], [], 0.0, *ctx._integrity_sweep[3:])
    assert critical(panels.integrity_findings(ctx))


def test_a_long_history_is_read_again_less_often(ctx, task, monkeypatch):
    from agent.kernel import integrity

    monkeypatch.setattr(integrity, "verify_all", lambda *a, **k: time.sleep(0.2) or [])
    monkeypatch.setattr(panels, "SWEEP_MAX_AGE_S", 0.0)
    began = time.monotonic()
    panels.integrity_findings(ctx)
    assert ctx._integrity_sweep[2] - began >= 0.2 / panels.SWEEP_SHARE
