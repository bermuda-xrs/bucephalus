from __future__ import annotations

import sqlite3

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


def _seed(conn, tmp_path):
    add_task(conn, "t1", "tune the turbine blades")
    add_artifact(conn, "a1", "t1", "doc", "turbine maintenance manual")
    add_artifact(conn, "a2", "t1", "answer", "turbine blades tuned to spec")
    search_mod.put(conn, "arsenal", "ars1", "def turbine_rpm(hz): ...\nconverts turbine hertz to rpm",
                   "task t1", Taint.TRUSTED)
    search_mod.put(conn, "run", "run1", "overnight turbine soak run", "run board", Taint.USER)
    search_mod.put(conn, "memory", "memory:0", "the user prefers turbine units in rpm", "MEMORY.md",
                   Taint.USER)
    _skill(conn, tmp_path, "turbine-tuning", "when tuning turbine blades")


@pytest.mark.parametrize("kind", search_mod.KINDS)
def test_each_kind_filters_to_itself(conn, tmp_path, kind):
    _seed(conn, tmp_path)
    hits = search_mod.find(conn, "turbine", kinds=[kind], k=20)
    assert hits and {h.kind for h in hits} == {kind}


def test_no_kinds_means_every_kind(conn, tmp_path):
    _seed(conn, tmp_path)
    assert {h.kind for h in search_mod.find(conn, "turbine", k=20)} == set(search_mod.KINDS)


def test_an_unknown_kind_is_refused(conn):
    with pytest.raises(ValueError):
        search_mod.find(conn, "turbine", kinds=["bogus"])


def test_untrusted_hits_are_flagged(conn, tmp_path):
    add_task(conn, "t0", "an unrelated goal")
    add_artifact(conn, "a1", "t0", "answer", "walrus ledger found", taint="trusted")
    search_mod.put(conn, "doc", "web1", "walrus ledger from the web", "https://example.test",
                   Taint.UNTRUSTED)
    search_mod.put(conn, "arsenal", "ars1", "def walrus_ledger(): ...", "task t0", Taint.TRUSTED)
    sid = _skill(conn, tmp_path, "walrus-import", "when reading a walrus ledger", trust="untrusted")
    taint = {h.id: h.taint for h in search_mod.find(conn, "walrus ledger", k=20)}
    assert taint == {"a1": Taint.UNTRUSTED, "web1": Taint.UNTRUSTED, "ars1": Taint.TRUSTED,
                     sid: Taint.UNTRUSTED}


def test_a_missing_fts5_build_fails_loudly():
    c = sqlite3.connect(":memory:")
    with pytest.raises(search_mod.SearchUnavailable):
        search_mod.find(c, "anything")


@pytest.mark.parametrize("query, top", [
    ("turbine hertz rpm", "ars1"),
    ("overnight soak", "run1"),
    ("maintenance manual", "a1"),
    ("what units does the user prefer", "memory:0"),
])
def test_fixed_queries_return_the_expected_top_hit(conn, tmp_path, query, top):
    _seed(conn, tmp_path)
    assert search_mod.find(conn, query)[0].id == top


def test_a_hit_is_one_line_and_the_full_body_comes_on_request(conn):
    body = "def turbine_rpm(hz: float) -> float\n" + "x = 1\n" * 200
    search_mod.put(conn, "arsenal", "ars1", body, "task t1", Taint.TRUSTED)
    h = search_mod.find(conn, "turbine_rpm")[0]
    assert h.summary == "def turbine_rpm(hz: float) -> float" and h.source == "task t1"
    assert search_mod.get(conn, "ars1") == body


def test_only_promoted_skills_are_indexed_and_status_changes_follow(conn, tmp_path):
    sid = _skill(conn, tmp_path, "gearbox-oil", "when changing gearbox oil", status="candidate")
    assert search_mod.find(conn, "gearbox oil", kinds=["skill"]) == []
    store = SkillStore(conn, tmp_path / "skills")
    store.set_status(sid, "promoted")
    assert [h.id for h in search_mod.find(conn, "gearbox oil", kinds=["skill"])] == [sid]
    store.set_status(sid, "demoted")
    assert search_mod.find(conn, "gearbox oil", kinds=["skill"]) == []


def test_a_rebuild_keeps_layer_rows_and_history_search_ignores_them(conn, tmp_path):
    _seed(conn, tmp_path)
    before = sorted(conn.execute("SELECT body, source, ref, kind, taint FROM search_index"))
    search_mod.rebuild(conn)
    assert sorted(conn.execute("SELECT body, source, ref, kind, taint FROM search_index")) == before
    assert search_mod.verify(conn)["consistent"]
    assert {h.source for h in search_mod.search(conn, "turbine", limit=20)} <= {"contract", "artifact"}


def test_put_cannot_forge_history_or_skills(conn):
    for kind, source in [("history", "x"), ("skill", "x"), ("doc", "artifact")]:
        with pytest.raises(ValueError):
            search_mod.put(conn, kind, "r", "body", source)


def test_memory_entries_are_synced_with_their_taint(conn, tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.write("memory", "the walrus prefers metric units", Taint.USER)
    store.write("user", "call me walrus", Taint.TRUSTED)
    search_mod.sync_memory(conn, store)
    search_mod.sync_memory(conn, store)
    hits = search_mod.find(conn, "walrus", kinds=["memory"])
    assert sorted((h.source, h.taint) for h in hits) == [("MEMORY.md", Taint.USER),
                                                          ("USER.md", Taint.TRUSTED)]


def test_a_database_from_before_the_layer_gains_the_taint_column(tmp_path):
    p = tmp_path / "old.db"
    c = open_db(p)
    add_task(c, "t1", "find the walrus ledger")
    c.execute("DROP TABLE search_index")
    c.execute("""CREATE VIRTUAL TABLE search_index USING fts5(body, source UNINDEXED, ref UNINDEXED,
                 task_id UNINDEXED, kind UNINDEXED, created_at UNINDEXED, tokenize='porter unicode61')""")
    c.commit()
    c.close()
    c = open_db(p)
    try:
        assert [h.id for h in search_mod.find(c, "walrus")] == ["t1"]
    finally:
        c.close()
