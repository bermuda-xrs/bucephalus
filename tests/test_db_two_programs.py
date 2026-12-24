import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent.kernel import db as dbm
from agent.kernel import search
from agent.kernel.events import EventLog
from agent.kernel.types import Taint
from agent.memory.store import MemoryStore

FIXTURES = Path(__file__).parent / "fixtures"
SRC = str(Path(__file__).resolve().parents[1] / "src")

WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from agent.kernel.db import connect, transaction
from agent.kernel.events import EventLog
conn = connect(sys.argv[2])
log = EventLog(conn)
print("ready", flush=True)
sys.stdin.readline()
for i in range(150):
    if sys.argv[3] == "alone":
        log.append("t1", "model.called", {"n": i})
    else:
        with transaction(conn) as w:
            EventLog(w).append("t1", "model.called", {"n": i})
"""

OPENER = """
import sys
sys.path.insert(0, sys.argv[1])
from agent.kernel.db import open_db
from agent.kernel.search import find
print("ready", flush=True)
sys.stdin.readline()
conn = open_db(sys.argv[2])
assert len(find(conn, "bookshelf", limit=20)) == 20
"""


def add_task(conn, tid, goal="goal"):
    conn.execute("INSERT INTO tasks(id, contract_json, status, budget_json, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                 (tid, json.dumps({"goal": goal}), "done", "{}", 1.0, 1.0))


def together(code, *argvs):
    kids = [subprocess.Popen([sys.executable, "-c", code, SRC, *map(str, a)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for a in argvs]
    for k in kids:
        k.stdout.readline()
    for k in kids:
        k.stdin.write("go\n")
        k.stdin.flush()
    out = [k.communicate(timeout=180)[1] for k in kids]
    assert [k.returncode for k in kids] == [0] * len(kids), "\n".join(out)


def test_programs_that_write_to_one_task_at_the_same_moment_all_get_through(tmp_path):
    path = tmp_path / "a.db"
    conn = dbm.open_db(path)
    add_task(conn, "t1")
    together(WRITER, (path, "alone"), (path, "alone"), (path, "together"))
    log = EventLog(conn)
    assert log.count("t1") == 450
    assert log.verify("t1") == (True, None)
    conn.close()


def test_a_write_that_breaks_another_rule_is_not_tried_forever(tmp_path):
    conn = dbm.open_db(tmp_path / "a.db")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        EventLog(conn).append("nobody", "model.called", {})
    conn.close()


def test_a_thread_in_a_transaction_and_a_thread_that_appends_do_not_block_each_other(tmp_path):
    conn = dbm.open_db(tmp_path / "a.db")
    add_task(conn, "t1")
    log, inside, failed = EventLog(conn), threading.Event(), []

    def append():
        inside.wait(30)
        try:
            log.append("t1", "model.called", {})
        except Exception as e:  # noqa: BLE001
            failed.append(e)

    t = threading.Thread(target=append)
    t.start()
    began = time.monotonic()
    with dbm.transaction(conn) as w:
        inside.set()
        time.sleep(0.3)
        EventLog(w).append("t1", "model.called", {})
    t.join(60)
    assert not failed and time.monotonic() - began < 20
    assert log.count("t1") == 2 and log.verify("t1")[0]
    conn.close()


def test_a_write_waits_for_a_read_still_open_on_the_same_connection(tmp_path):
    conn = dbm.open_db(tmp_path / "a.db")
    for i in range(5):
        add_task(conn, f"t{i}")
    reading = conn.execute("SELECT * FROM tasks")
    reading.fetchone()
    other = dbm.connect(tmp_path / "a.db")
    other.execute("UPDATE tasks SET status='failed' WHERE id='t1'")
    other.close()
    timer = threading.Timer(0.5, reading.close)
    timer.start()
    conn.execute("UPDATE tasks SET status='pending' WHERE id='t2'")
    timer.join()
    assert dict(conn.execute("SELECT id, status FROM tasks"))["t2"] == "pending"
    conn.close()


def test_a_new_database_waits_for_the_program_that_is_making_it(tmp_path):
    path = tmp_path / "new.db"
    first = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    first.execute("CREATE TABLE q(a)")
    first.execute("BEGIN IMMEDIATE")
    timer = threading.Timer(0.5, lambda: first.execute("COMMIT"))
    timer.start()
    conn = dbm.connect(path)
    timer.join()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()
    first.close()


def old_database(path, schema="schema-2026-09-13.sql", tasks=300):
    c = sqlite3.connect(path, isolation_level=None)
    c.executescript((FIXTURES / schema).read_text(encoding="utf-8"))
    c.execute("BEGIN")
    for i in range(tasks):
        c.execute("INSERT INTO tasks(id, contract_json, status, budget_json, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                  (f"t{i}", json.dumps({"goal": f"tidy the bookshelf {i}"}), "done", "{}", 1.0, 1.0))
        c.execute("INSERT INTO calls(task_id, backend, purpose, input_tokens, output_tokens, cost_usd, wall_ms, created_at) "
                  "VALUES (?, 'cloud', 'step', 10, 5, 0.25, 7, 1.0)", (f"t{i}",))
    c.execute("COMMIT")
    c.close()


@pytest.mark.parametrize("schema", ["schema-2026-09-13.sql", "schema-2026-09-17.sql"])
def test_programs_that_open_an_old_database_at_once_upgrade_it_once(tmp_path, schema):
    for n in range(3):
        path = tmp_path / f"old{n}.db"
        old_database(path, schema)
        together(OPENER, *[(path,)] * 4)
        conn = dbm.open_db(path)
        assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 300
        assert conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0] == 300
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        conn.close()


def test_an_upgrade_that_stops_halfway_leaves_the_old_database_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old_database(path, tasks=3)

    def shape():
        c = sqlite3.connect(path)
        try:
            return sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'search_index_%'"),
                          key=str), c.execute("SELECT COUNT(*) FROM calls").fetchone()
        finally:
            c.close()

    before = shape()
    with monkeypatch.context() as m:
        m.setattr(dbm, "_plans_keyed_by_task", lambda conn: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            dbm.open_db(path)
    assert shape() == before
    conn = dbm.open_db(path)
    assert len(search.find(conn, "bookshelf")) == 3
    conn.close()


def test_tasks_from_before_search_existed_are_found(tmp_path):
    path = tmp_path / "a.db"
    conn = dbm.open_db(path)
    add_task(conn, "t_august", "tidy the bookshelf")
    add_task(conn, "t_new", "water the plants")
    EventLog(conn).append("t_new", "tool.intent", {"tool": "read_file", "preview": "x"})
    conn.execute("DELETE FROM search_index WHERE task_id='t_august'")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = dbm.open_db(path)
    assert [f.id for f in search.find(conn, "bookshelf")] == ["t_august"]
    asked = []
    conn.set_trace_callback(asked.append)
    dbm.init_schema(conn)
    conn.set_trace_callback(None)
    assert not [s for s in asked if "INTO search_index" in s or "BEGIN" in s], "a second start does it all again"
    conn.close()


def test_a_start_reads_only_the_memory_rows_of_the_search_table(tmp_path):
    conn = dbm.open_db(tmp_path / "a.db")
    store = MemoryStore(tmp_path / "mem")
    store.write("memory", "the walrus prefers metric units", Taint.USER)
    conn.execute("BEGIN")
    for i in range(20000):
        conn.execute("INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer) "
                     "VALUES ('some words of a tool', 'ledger', ?, 't', 'tool_output', 1, 'ledger')", (str(i),))
    conn.execute("COMMIT")
    search.sync_memory(conn, store)

    def steps(work):
        n = [0]
        conn.set_progress_handler(lambda: n.__setitem__(0, n[0] + 1), 100)
        work()
        conn.set_progress_handler(None, 0)
        return n[0]

    changes = conn.execute("PRAGMA data_version").fetchone()
    assert steps(lambda: search.sync_memory(conn, store)) < 20
    assert conn.execute("PRAGMA data_version").fetchone() == changes, "nothing changed, so nothing is written"
    store.write("memory", "the walrus likes tea", Taint.USER)
    search.sync_memory(conn, store)
    assert len(search.find(conn, "walrus", layers=["memory"])) == 2
    assert conn.execute("SELECT COUNT(*) FROM search_index WHERE rowid < 0").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0] == 20002
    conn.close()


def test_memory_rows_of_an_older_version_are_not_kept_twice(tmp_path):
    path = tmp_path / "a.db"
    conn = dbm.open_db(path)
    conn.execute("INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer) "
                 "VALUES ('a forgotten walrus', 'MEMORY.md', 'memory:0', '', 'memory', 1, 'user', 'memory')")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = dbm.open_db(path)
    search.sync_memory(conn, MemoryStore(tmp_path / "mem"))
    assert search.find(conn, "walrus") == []
    conn.close()


CLOSE_IN_USE = """
import sys, threading, time
from agent.kernel.db import open_db
from agent.kernel.events import EventLog
ends = []
for n in range(40):
    c = open_db(sys.argv[1])
    c.execute("INSERT OR IGNORE INTO tasks(id, contract_json, status, budget_json, created_at, updated_at) VALUES ('t','{}','done','{}',0,0)")
    def work():
        try:
            while True:
                EventLog(c).append("t", "model.called", {})
                for _ in c.execute("SELECT * FROM events LIMIT 50"): pass
                c.execute("SELECT * FROM events LIMIT 50").fetchall()
        except Exception as e:
            ends.append(f"{type(e).__name__}: {e}")
    threads = [threading.Thread(target=work) for _ in range(3)]
    [t.start() for t in threads]
    time.sleep(0.004 * (n % 10))
    c.close()
    [t.join(20) for t in threads]
print(len(ends), set(ends))
"""


def test_closing_a_database_that_other_threads_use_does_not_end_the_program(tmp_path):
    r = subprocess.run([sys.executable, "-c", CLOSE_IN_USE, str(tmp_path / "a.db")], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(Path(dbm.__file__).parents[2])})
    assert r.returncode == 0, f"exit {r.returncode}: {r.stderr[-600:]}"
    assert r.stdout.strip() == "120 {'ProgrammingError: Cannot operate on a closed database.'}", r.stdout


def test_closing_waits_for_a_read_and_a_second_close_is_quiet(tmp_path):
    conn = dbm.open_db(tmp_path / "a.db")
    slow = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000000) SELECT COUNT(*) FROM n"
    got = []
    t = threading.Thread(target=lambda: got.append(conn.execute(slow) and "ran to its end"))
    t.start()
    end = time.monotonic() + 20
    while not conn.in_use:
        assert time.monotonic() < end, "the read never started"
        time.sleep(0.001)
    conn.close()
    t.join(30)
    assert got == ["ran to its end"]
    conn.close()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    (tmp_path / "a.db").unlink()



def test_a_thread_finds_the_database_after_the_program_changed_its_folder(tmp_path, monkeypatch):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    conn, found = dbm.open_db("a.db"), []
    add_task(conn, "t1")
    monkeypatch.chdir(tmp_path / "elsewhere")
    t = threading.Thread(target=lambda: found.append(conn.execute("SELECT id FROM tasks").fetchall()))
    t.start()
    t.join(60)
    conn.close()
    assert found == [[("t1",)]]
    assert not (tmp_path / "elsewhere" / "a.db").exists()
