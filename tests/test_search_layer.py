from __future__ import annotations

import json
import sqlite3
import time

import pytest

from agent.kernel import search as search_mod
from agent.kernel.db import open_db
from agent.kernel.types import Taint
from agent.memory.store import MemoryStore
from agent.skills.store import SkillStore
from test_search_history import add_artifact, add_task


@pytest.fixture()
def conn(tmp_path):
    c = open_db(tmp_path / "s.db")
    yield c
    c.close()


def _skill(conn, tmp_path, name, applies, status="promoted", trust=None):
    prov = {"trust": trust} if trust else {}
    return SkillStore(conn, tmp_path / "skills").store(
        name, f"# {name}\n\nSteps.\n", {"applies_when": applies}, prov, status=status)


def _arsenal(conn, iid, task_id, signature, description, taint=Taint.TRUSTED, url=None):
    prov = [{"url": url}] if url else [{"task": task_id}]
    conn.execute(
        """INSERT INTO arsenal(id, task_id, code, test, signature, description, provenance_json, taint, status,
                               created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (iid, task_id, "x = 1\n", "assert x\n", signature, description, json.dumps(prov), Taint(taint).value,
         "verified", time.time()))
    conn.commit()


def _seed(conn, tmp_path):
    add_task(conn, "t1", "tune the turbine blades")
    add_artifact(conn, "a1", "t1", "doc", "turbine maintenance manual")
    add_artifact(conn, "a2", "t1", "answer", "turbine blades tuned to spec")
    add_artifact(conn, "a3", "t1", "tool_output", "turbine telemetry dump", taint="untrusted")
    _arsenal(conn, "ars_000000000001", "t1", "def turbine_rpm(hz)", "converts turbine hertz to rpm")
    store = MemoryStore(tmp_path / "mem")
    store.write("memory", "the user prefers turbine units in rpm", Taint.USER)
    search_mod.sync_memory(conn, store)
    return _skill(conn, tmp_path, "turbine-tuning", "when tuning turbine blades")


@pytest.mark.parametrize("layer", search_mod.LAYERS)
def test_each_layer_filters_to_itself(conn, tmp_path, layer):
    _seed(conn, tmp_path)
    hits = search_mod.find(conn, "turbine", layers=[layer], limit=20)
    assert hits and {h.layer for h in hits} == {layer}


def test_no_layers_means_every_layer(conn, tmp_path):
    _seed(conn, tmp_path)
    assert {h.layer for h in search_mod.find(conn, "turbine", limit=20)} == set(search_mod.LAYERS)


def test_every_writer_stores_the_layer_it_belongs_to(conn, tmp_path):
    sid = _seed(conn, tmp_path)
    assert dict(conn.execute("SELECT ref, layer FROM search_index")) == {
        "t1": "history", "a1": "history", "a2": "history", "a3": "ledger", "ars_000000000001": "arsenal",
        "memory:0": "memory", sid: "skill"}


def test_an_unknown_layer_is_refused(conn):
    with pytest.raises(ValueError):
        search_mod.find(conn, "turbine", layers=["bogus"])


def test_untrusted_hits_are_flagged(conn, tmp_path):
    add_task(conn, "t0", "an unrelated goal")
    add_artifact(conn, "a1", "t0", "answer", "walrus ledger found", taint="trusted")
    _arsenal(conn, "ars_000000000001", "t0", "def walrus_ledger()", "reads a walrus ledger")
    _arsenal(conn, "ars_000000000002", "t0", "def walrus_web()", "walrus ledger from the web", Taint.UNTRUSTED,
             url="https://example.test")
    sid = _skill(conn, tmp_path, "walrus-import", "when reading a walrus ledger", trust="untrusted")
    taint = {h.id: h.taint for h in search_mod.find(conn, "walrus ledger", limit=20)}
    assert taint == {"a1": Taint.UNTRUSTED, "ars_000000000001": Taint.TRUSTED,
                     "ars_000000000002": Taint.UNTRUSTED, sid: Taint.UNTRUSTED}


def test_a_missing_fts5_build_fails_loudly():
    c = sqlite3.connect(":memory:")
    with pytest.raises(search_mod.SearchUnavailable):
        search_mod.find(c, "anything")


@pytest.mark.parametrize("query, top", [
    ("turbine hertz rpm", "ars_000000000001"),
    ("maintenance manual", "a1"),
    ("what units does the user prefer", "memory:0"),
])
def test_fixed_queries_return_the_expected_top_hit(conn, tmp_path, query, top):
    _seed(conn, tmp_path)
    assert search_mod.find(conn, query)[0].id == top


def test_an_arsenal_row_follows_its_item(conn):
    add_task(conn, "t1", "goal")
    _arsenal(conn, "ars_000000000001", "t1", "def first()", "gearbox ratio")
    conn.execute("UPDATE arsenal SET description='flange torque', taint='untrusted' WHERE id='ars_000000000001'")
    conn.commit()
    assert search_mod.find(conn, "gearbox", layers=["arsenal"]) == []
    [h] = search_mod.find(conn, "flange torque", layers=["arsenal"])
    assert h.taint is Taint.UNTRUSTED and h.source == "task t1"
    conn.execute("DELETE FROM arsenal WHERE id='ars_000000000001'")
    conn.commit()
    assert search_mod.find(conn, "flange torque", layers=["arsenal"]) == []


def test_only_promoted_skills_are_indexed_and_status_changes_follow(conn, tmp_path):
    sid = _skill(conn, tmp_path, "gearbox-oil", "when changing gearbox oil", status="candidate")
    assert search_mod.find(conn, "gearbox oil", layers=["skill"]) == []
    store = SkillStore(conn, tmp_path / "skills")
    store.set_status(sid, "promoted")
    assert [h.id for h in search_mod.find(conn, "gearbox oil", layers=["skill"])] == [sid]
    store.set_status(sid, "demoted")
    assert search_mod.find(conn, "gearbox oil", layers=["skill"]) == []


def test_a_rebuild_reproduces_every_layer(conn, tmp_path):
    _seed(conn, tmp_path)
    before = sorted(conn.execute("SELECT body, source, ref, kind, taint, layer FROM search_index"))
    search_mod.rebuild(conn)
    assert sorted(conn.execute("SELECT body, source, ref, kind, taint, layer FROM search_index")) == before
    assert search_mod.verify(conn)["consistent"]


def test_memory_entries_are_synced_with_their_taint(conn, tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.write("memory", "the walrus prefers metric units", Taint.USER)
    store.write("user", "call me walrus", Taint.TRUSTED)
    search_mod.sync_memory(conn, store)
    search_mod.sync_memory(conn, store)
    hits = search_mod.find(conn, "walrus", layers=["memory"])
    assert sorted((h.source, h.taint) for h in hits) == [("MEMORY.md", Taint.USER),
                                                          ("USER.md", Taint.TRUSTED)]


def test_a_database_from_before_the_layer_column_is_rebuilt_with_it(tmp_path):
    p = tmp_path / "old.db"
    c = open_db(p)
    add_task(c, "t1", "find the walrus ledger")
    _arsenal(c, "ars_000000000001", "t1", "def walrus()", "walrus counter")
    for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_search%'"):
        c.execute(f"DROP TRIGGER {name}")
    c.execute("DROP TABLE search_index")
    c.execute("""CREATE VIRTUAL TABLE search_index USING fts5(body, source UNINDEXED, ref UNINDEXED,
                 task_id UNINDEXED, kind UNINDEXED, created_at UNINDEXED, tokenize='porter unicode61')""")
    c.commit()
    c.close()
    c = open_db(p)
    try:
        assert sorted(h.id for h in search_mod.find(c, "walrus")) == ["ars_000000000001", "t1"]
        add_task(c, "t2", "another walrus goal")
        assert {h.layer for h in search_mod.find(c, "walrus", limit=20)} == {"history", "arsenal"}
    finally:
        c.close()


@pytest.mark.parametrize("status", [None, "candidate"])
def test_without_a_skill_in_use_the_history_is_not_searched_for_one(conn, tmp_path, monkeypatch, status):
    from agent.kernel import db

    add_task(conn, "t1", "tune the turbine blades")
    if status:
        _skill(conn, tmp_path, "turbine-tuning", "when tuning turbine blades", status=status)
    asked, real = [], db._Cursor.execute

    def execute(self, sql, *a):
        asked.append(sql)
        return real(self, sql, *a)

    monkeypatch.setattr(db._Cursor, "execute", execute)
    assert search_mod.find(conn, "turbine", layers=("skill",)) == []
    assert not [q for q in asked if "search_index" in q]
    assert search_mod.find(conn, "turbine", layers=("skill", "history"))
