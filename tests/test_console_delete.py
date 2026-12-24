from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.control import conversations
from agent.control.server import create_app
from agent.kernel.integrity import checkpoint, critical, verify_all
from agent.kernel.removal import TOMBSTONE
from agent.kernel.tasks import create_task, load_task, set_status
from agent.kernel.types import Budget, Taint, TaskContract, TaskStatus
from agent.ledger.artifacts import write_artifact
from test_console_reskin_guards import UI, _calls

SECRET = "ZEBRAQUARTZ-PRIVATE-GOAL"
PHRASE = "delete"


@pytest.fixture
def api(ctx, workspace):
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    c.headers["Authorization"] = "Bearer " + app.state.token
    return c


def _fill(ctx, tid):
    ctx.log.append(tid, "model.called", {"purpose": "step", "step": 0})
    ctx.log.append(tid, "tool.intent", {"tool": "read_file", "step": 0, "key": f"key-{tid}", "preview": SECRET})
    ctx.log.append(tid, "tool.receipt", {"key": f"key-{tid}", "ok": True})
    write_artifact(ctx.conn, tid, "answer", f"answer about {SECRET}", Taint.TRUSTED, {"by": "test"})
    now = time.time()
    ctx.conn.execute("INSERT INTO receipts(idempotency_key, tool_name, args_hash, result_json, created_at) "
                     "VALUES (?,?,?,?,?)", (f"key-{tid}", "read_file", "h", f'"{SECRET}"', now))
    ctx.conn.execute("INSERT INTO plans(id, task_id, body_json, status, created_at) VALUES (?,?,?,?,?)",
                     ("p1", tid, f'{{"goal": "{SECRET}"}}', "approved", now))
    ctx.conn.execute("INSERT INTO approvals(id, task_id, tool, args_json, preview, reason, status, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (f"a-{tid}", tid, "write_file", "{}", SECRET, "r", "approved", now))
    ctx.conn.execute("INSERT INTO review_decisions(task_id, tool, arg_taint, verdict, rationale, backend, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (tid, "write_file", "trusted", "approve", SECRET, "mock", now))
    ctx.conn.execute("INSERT INTO calls(task_id, backend, purpose, input_tokens, output_tokens, created_at) "
                     "VALUES (?,?,?,?,?,?)", (tid, "mock", "step", 10, 5, now))
    ctx.conn.commit()
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, tid), TaskStatus.DONE)
    checkpoint(ctx.log, ctx.anchor, tid)


@pytest.fixture
def conv(ctx):
    c = conversations.create(ctx.conn, "Private work")
    ids = [conversations.add_message(ctx, c["id"], f"{SECRET} part {i}", ["work"], None, None)["task_id"]
           for i in range(2)]
    for t in ids:
        _fill(ctx, t)
    return c["id"], ids


def delete(api, cid, phrase=PHRASE):
    return api.post(f"/conversations/{cid}/delete", json={"phrase": phrase})


def _dump(conn) -> str:
    out = []
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table') AND name NOT LIKE 'sqlite_%'"):
        try:
            out += [repr(r) for r in conn.execute(f'SELECT * FROM "{name}"')]
        except sqlite3.OperationalError:
            continue
    return "\n".join(out)


def test_deleting_a_conversation_erases_every_trace_of_its_content(ctx, api, conv):
    cid, ids = conv
    assert SECRET in _dump(ctx.conn)
    r = delete(api, cid)
    assert r.status_code == 200, r.text
    assert sorted(r.json()["removed"]) == sorted(ids)
    assert SECRET not in _dump(ctx.conn)
    assert ctx.conn.execute("SELECT COUNT(*) FROM conversations WHERE id=?", (cid,)).fetchone()[0] == 0
    for t in ids:
        assert ctx.conn.execute("SELECT COUNT(*) FROM events WHERE task_id=?", (t,)).fetchone()[0] == 0


def test_the_text_is_gone_from_the_database_files_too(ctx, api, conv):
    delete(api, conv[0])
    db = Path(ctx.config.resolve_state(ctx.config.db_path))
    for f in (db, db.with_name(db.name + "-wal")):
        if f.exists():
            assert SECRET.encode() not in f.read_bytes(), f.name


@pytest.mark.parametrize("more", range(0, 60, 6))
def test_the_text_is_gone_from_the_files_however_the_tables_grew(ctx, api, conv, more):
    # a table that outgrows its first page leaves a copy of the first rows behind in it
    other = create_task(ctx.conn, ctx.log, TaskContract(goal="other"), Budget(usd=1, seconds=60))
    for n in range(more):
        ctx.log.append(other.id, "model.called", {"n": n})
    delete(api, conv[0])
    db = Path(ctx.config.resolve_state(ctx.config.db_path))
    assert not [f.name for f in (db, db.with_name(db.name + "-wal")) if f.exists() and SECRET.encode() in f.read_bytes()]


def test_spend_and_trial_counts_stay(ctx, api, conv):
    before = ctx.conn.execute("SELECT COUNT(*), SUM(input_tokens) FROM calls").fetchone()
    delete(api, conv[0])
    assert ctx.conn.execute("SELECT COUNT(*), SUM(input_tokens) FROM calls").fetchone() == before


def test_verify_reports_a_removal_as_removed_not_as_tampering(ctx, api, conv):
    delete(api, conv[0])
    found = verify_all(ctx.conn, ctx.log, ctx.anchor)
    assert critical(found) == []
    removed = [f for f in found if "removed" in f["detail"]]
    assert len(removed) == 2 and all(f["severity"] == "info" for f in removed)
    assert all(t in ctx.anchor.all_tasks() for t in (TOMBSTONE + i for i in conv[1]))


def test_deleting_rows_by_hand_is_still_tampering(ctx, conv):
    _, ids = conv
    for t in ids:
        for table in ("events", "artifacts", "plans", "approvals", "conversation_tasks"):
            ctx.conn.execute(f"DELETE FROM {table} WHERE task_id=?", (t,))
        ctx.conn.execute("DELETE FROM tasks WHERE id=?", (t,))
    ctx.conn.commit()
    assert len(critical(verify_all(ctx.conn, ctx.log, ctx.anchor))) == 2


def test_a_forged_tombstone_row_without_the_anchor_line_is_still_tampering(ctx, conv):
    _, ids = conv
    t = ids[0]
    for table in ("events", "artifacts", "plans", "approvals", "conversation_tasks"):
        ctx.conn.execute(f"DELETE FROM {table} WHERE task_id=?", (t,))
    ctx.conn.execute("DELETE FROM tasks WHERE id=?", (t,))
    ctx.conn.execute("INSERT INTO task_tombstones(task_id, removed_at, head, events) VALUES (?,?,?,?)",
                     (t, time.time(), "0" * 64, 0))
    ctx.conn.commit()
    assert [f["task_id"] for f in critical(verify_all(ctx.conn, ctx.log, ctx.anchor))] == [t]


def test_a_delegated_task_goes_with_its_parent(ctx, api, conv):
    cid, ids = conv
    child = create_task(ctx.conn, ctx.log, TaskContract(goal=f"{SECRET} child", artifact_scope=["work"]),
                        Budget(usd=1.0, seconds=60), parent_id=ids[0]).id
    r = delete(api, cid)
    assert child in r.json()["removed"] and SECRET not in _dump(ctx.conn)


def test_a_running_task_is_not_deleted(ctx, api, conv):
    cid, ids = conv
    set_status(ctx.conn, ctx.log, load_task(ctx.conn, ids[1]), TaskStatus.RUNNING)
    assert delete(api, cid).status_code == 409
    assert SECRET in _dump(ctx.conn)


def test_a_task_whose_record_is_already_broken_is_not_deleted(ctx, api, conv):
    cid, ids = conv
    ctx.conn.execute("UPDATE events SET payload_json='{}' WHERE task_id=? AND seq=1", (ids[0],))
    ctx.conn.commit()
    r = delete(api, cid)
    assert r.status_code == 409 and "evidence" in r.json()["detail"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM tasks WHERE id=?", (ids[0],)).fetchone()[0] == 1


def test_it_needs_the_typed_word_and_a_real_conversation(api, conv):
    assert delete(api, conv[0], "yes").status_code == 400
    assert delete(api, "c_nothing").status_code == 404


def test_the_task_checkpoints_on_disk_go_too(ctx, api, conv):
    cid, ids = conv
    shadow = Path(ctx.config.resolve_state("shadow"))
    for t in ids:
        (shadow / t).mkdir(parents=True)
        (shadow / t / "HEAD").write_text("ref", encoding="utf-8")
    keep = shadow / "t_someone_else"
    keep.mkdir()
    delete(api, cid)
    assert not any((shadow / t).exists() for t in ids) and keep.exists()


def test_the_page_offers_delete_through_its_route():
    assert ("POST", "/conversations/{}/delete") in _calls(UI)
    assert "deleteConversation" in UI


def test_if_the_anchor_cannot_be_written_nothing_is_deleted(ctx, api, conv, monkeypatch):
    def fail(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ctx.anchor, "record", fail)
    assert delete(api, conv[0]).status_code == 500
    assert SECRET in _dump(ctx.conn)
    assert ctx.conn.execute("SELECT COUNT(*) FROM conversations WHERE id=?", (conv[0],)).fetchone()[0] == 1


def test_a_failed_removal_leaves_no_marker_that_could_hide_a_later_hand_deletion(ctx, api, conv, monkeypatch):
    cid, ids = conv
    import agent.kernel.removal as removal

    monkeypatch.setattr(removal, "DETACH", removal.DETACH + ("no_such_table",))
    assert delete(api, cid).status_code == 500
    monkeypatch.undo()
    assert SECRET in _dump(ctx.conn)
    for t in ids:
        for table in ("events", "artifacts", "plans", "approvals", "conversation_tasks"):
            ctx.conn.execute(f"DELETE FROM {table} WHERE task_id=?", (t,))
        ctx.conn.execute("DELETE FROM tasks WHERE id=?", (t,))
    ctx.conn.commit()
    assert len(critical(verify_all(ctx.conn, ctx.log, ctx.anchor))) == 2, "a revoked marker excuses nothing"


def test_an_anchor_marker_without_the_matching_database_row_excuses_nothing(ctx, conv):
    _, ids = conv
    t = ids[0]
    ctx.anchor.record(TOMBSTONE + t, ctx.log.head(t))
    for table in ("events", "artifacts", "plans", "approvals", "conversation_tasks"):
        ctx.conn.execute(f"DELETE FROM {table} WHERE task_id=?", (t,))
    ctx.conn.execute("DELETE FROM tasks WHERE id=?", (t,))
    ctx.conn.commit()
    assert [f["task_id"] for f in critical(verify_all(ctx.conn, ctx.log, ctx.anchor))] == [t]


def test_a_marker_for_a_task_still_present_is_reported_as_unfinished(ctx, conv):
    t = conv[1][0]
    ctx.anchor.record(TOMBSTONE + t, ctx.log.head(t))
    found = [f for f in verify_all(ctx.conn, ctx.log, ctx.anchor) if f["task_id"] == t]
    assert found and "did not finish" in found[0]["detail"]


def test_a_removal_that_fails_part_way_changes_nothing(ctx, api, conv, monkeypatch):
    cid, ids = conv
    import agent.kernel.removal as removal

    def counts():
        return [ctx.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE task_id=?", (i,)).fetchone()[0]
                for t in ("events", "artifacts", "plans", "approvals", "search_index") for i in ids]

    before = counts()
    monkeypatch.setattr(removal, "DETACH", removal.DETACH + ("no_such_table",))
    assert delete(api, cid).status_code == 500
    assert counts() == before
    assert all(ok for ok, _ in map(ctx.log.verify, ids))


def test_a_write_from_another_thread_is_not_lost_when_a_removal_fails(ctx, api, conv, monkeypatch):
    import threading

    import agent.kernel.removal as removal

    other = conversations.create(ctx.conn, "Someone else")["id"]
    writer = threading.Thread(target=lambda: ctx.conn.execute(
        "UPDATE conversations SET title='renamed' WHERE id=?", (other,)))

    class WriteThenFail(str):
        def __format__(self, spec):
            writer.start()
            writer.join(0.5)
            return "no_such_table"

    monkeypatch.setattr(removal, "DETACH", (WriteThenFail("x"),))
    assert delete(api, conv[0]).status_code == 500
    writer.join(10)
    assert ctx.conn.execute("SELECT title FROM conversations WHERE id=?", (other,)).fetchone()[0] == "renamed"


def _everywhere(ctx) -> str:
    root = Path(ctx.config.root)
    files = [p for p in root.rglob("*") if p.is_file() and "work" not in p.relative_to(root).parts[:1]]
    return _dump(ctx.conn) + "\n".join(p.read_bytes().decode("utf-8", "replace") for p in files)


def test_nothing_a_task_wrote_outside_the_workspace_outlives_it(ctx, api, conv):
    from agent.ledger.semantic_cache import cached_op
    from agent.plan.board import write_board
    from agent.plan.types import Plan, PlanStep
    from agent.schedule import notify_parked

    cid, ids = conv
    other = create_task(ctx.conn, ctx.log, TaskContract(goal="other", artifact_scope=["work"]), Budget(usd=1, seconds=60))
    for tid, text in ((ids[0], f"output with {SECRET}"), (other.id, "another output")):
        write_artifact(ctx.conn, tid, "tool_output", text, Taint.UNTRUSTED, {"tool": "read_file"})
        cached_op(ctx.conn, "condense", text, Taint.UNTRUSTED, lambda text=text: {"text": "summary: " + text})
        write_board(ctx, load_task(ctx.conn, tid), Plan(objective=text, steps=[PlanStep(id="1", intent=text)]))
    ctx.conn.execute("UPDATE approvals SET status='pending' WHERE id=?", (f"a-{ids[0]}",))
    notify_parked(ctx, ids[0], f"a-{ids[0]}")
    ctx.conn.execute("UPDATE approvals SET status='denied' WHERE id=?", (f"a-{ids[0]}",))
    checkpoint(ctx.log, ctx.anchor, ids[0])
    assert SECRET in _everywhere(ctx)
    assert delete(api, cid).status_code == 200
    assert SECRET not in _everywhere(ctx)
    left = _everywhere(ctx)
    assert "summary: another output" in left and "# another output" in left, "another task lost its own"


def _checkpoint_files(ctx, tid):
    folder = Path(ctx.config.resolve_state("shadow")) / tid / "objects"
    folder.mkdir(parents=True)
    (folder / "blob").write_text(SECRET, encoding="utf-8")
    (folder / "blob").chmod(0o444)  # git writes its objects read-only
    return folder.parent


def test_read_only_checkpoint_files_go_too(ctx, api, conv):
    folder = _checkpoint_files(ctx, conv[1][0])
    assert delete(api, conv[0]).status_code == 200
    assert not folder.exists()


def test_a_link_among_the_checkpoint_files_is_not_followed(ctx, api, conv, tmp_path):
    from conftest import make_dir_link

    folder, outside = _checkpoint_files(ctx, conv[1][0]), tmp_path / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("mine", encoding="utf-8")
    (outside / "mine.txt").chmod(0o444)
    if not make_dir_link(folder / "link", outside):
        pytest.skip("no links here")
    before = (outside / "mine.txt").stat().st_mode
    assert delete(api, conv[0]).status_code == 200
    assert not folder.exists() and (outside / "mine.txt").stat().st_mode == before


def test_a_cleanup_that_failed_is_finished_at_the_next_start(ctx, api, conv, monkeypatch):
    import shutil

    from agent.context import AgentContext

    cid, ids = conv
    folder, keep = _checkpoint_files(ctx, ids[0]), _checkpoint_files(ctx, "t_not_deleted")
    with monkeypatch.context() as m:
        m.setattr(shutil, "rmtree", lambda *a, **k: None)
        r = delete(api, cid)
    assert r.status_code == 200 and folder.exists()
    assert r.json()["unfinished"] == [ids[0]]
    AgentContext(ctx.config, backends=ctx.backends).close()
    assert not folder.exists() and keep.exists()


def test_the_conversation_goes_in_the_same_step_as_its_tasks(ctx, api, conv, monkeypatch):
    import agent.kernel.removal as removal

    monkeypatch.setattr(removal, "_erase", lambda *a: (_ for _ in ()).throw(SystemExit("the program stops here")))
    with pytest.raises(BaseException):
        delete(api, conv[0])
    assert ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0


def test_an_empty_conversation_can_be_deleted(ctx, api):
    cid = conversations.create(ctx.conn, "empty")["id"]
    assert delete(api, cid).json()["removed"] == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
