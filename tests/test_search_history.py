from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent.kernel import search as search_mod  # noqa: E402
from agent.kernel.db import open_db  # noqa: E402
from agent.kernel.types import Taint  # noqa: E402


@pytest.fixture()
def conn(tmp_path):
    c = open_db(tmp_path / "s.db")
    yield c
    c.close()


class _Cfg:
    isolate_retrieval = False


def _ctx(conn):
    class Ctx:
        pass
    c = Ctx()
    c.conn = conn
    c.config = _Cfg()
    return c


def add_task(conn, tid, goal, parent=None, criterion="expected_value"):
    import json
    import time
    conn.execute(
        """INSERT INTO tasks(id, parent_id, contract_json, status, budget_json,
                             created_at, updated_at)
           VALUES (?,?,?,?,?,?,?)""",
        (tid, parent,
         json.dumps({"goal": goal, "success_criterion": criterion,
                     "artifact_scope": ["work"]}),
         "done", "{}", time.time(), time.time()))
    conn.commit()


def add_artifact(conn, aid, tid, kind, content, taint="trusted"):
    import time
    conn.execute(
        """INSERT INTO artifacts(id, task_id, kind, content, taint,
                                 origin_json, n_tokens, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (aid, tid, kind, content, taint, "{}", len(content) // 4, time.time()))
    conn.commit()


def test_search_finds_content_from_a_prior_session(conn):
    add_task(conn, "t_old", "Calculate the escape velocity of Titan")
    add_artifact(conn, "a1", "t_old", "answer", "escape velocity is 2639 m/s")
    add_task(conn, "t_new", "Something completely unrelated about pastry")

    hits = search_mod.find(conn, "escape velocity", layers=("history",))
    assert hits, "a goal and an answer from an earlier task must be findable"
    assert {h.task_id for h in hits} == {"t_old"}
    assert any("escape" in h.snippet.lower() for h in hits)


def test_results_carry_untrusted_even_when_the_artifact_is_trusted(conn):
    add_task(conn, "t1", "goal about widgets")
    add_artifact(conn, "a1", "t1", "answer", "widgets are made of tungsten",
                 taint="trusted")
    row = conn.execute("SELECT taint FROM artifacts WHERE id='a1'").fetchone()
    assert row[0] == "trusted", "fixture must actually be a trusted artifact"

    hits = search_mod.find(conn, "tungsten", layers=("history",))
    assert hits
    assert all(h.taint is Taint.UNTRUSTED for h in hits)


def test_the_chain_still_verifies_after_indexing(conn):
    from agent.kernel.events import EventLog

    add_task(conn, "t1", "a goal worth indexing")
    log = EventLog(conn)
    for i in range(5):
        log.append("t1", "task.budget_spent", {"i": i})
    head_before = log.head("t1")
    assert log.verify("t1") == (True, None)

    add_artifact(conn, "a1", "t1", "answer", "indexed content here")
    search_mod.rebuild(conn)
    assert search_mod.find(conn, "indexed", layers=("history",))

    assert log.verify("t1") == (True, None), (
        "building or rebuilding the index must not disturb the chain")
    assert log.head("t1") == head_before, (
        "indexing must not append to the event log at all")


def test_a_rebuild_reproduces_the_index_exactly(conn):
    add_task(conn, "t1", "first goal about turbines")
    add_task(conn, "t2", "second goal about gearboxes", parent="t1")
    add_artifact(conn, "a1", "t1", "answer", "turbine answer")
    add_artifact(conn, "a2", "t2", "plan", "gearbox plan")

    def snapshot():
        return sorted(conn.execute(
            "SELECT body, source, ref, task_id, kind FROM search_index"))

    built_by_triggers = snapshot()
    assert built_by_triggers, "the triggers must have populated it"

    search_mod.rebuild(conn)
    assert snapshot() == built_by_triggers


def test_tool_output_is_never_indexed(conn):
    add_task(conn, "t1", "a goal")
    add_artifact(conn, "a1", "t1", "tool_output",
                 "drwxr-xr-x listing noise everywhere", taint="untrusted")
    add_artifact(conn, "a2", "t1", "answer", "the real answer")

    assert not search_mod.find(conn, "listing", layers=("history",))
    assert search_mod.find(conn, "real", layers=("history",))

    search_mod.rebuild(conn)
    assert not search_mod.find(conn, "listing", layers=("history",)), (
        "the rebuild path must exclude the same kinds as the triggers")
    v = search_mod.verify(conn)
    assert v["consistent"] and v["excluded_tool_outputs"] == 1


def test_results_are_bounded_and_paginated(conn):
    add_task(conn, "t1", "a goal")
    for i in range(40):
        add_artifact(conn, f"a{i}", "t1", "answer", f"repeated marker text {i}")

    assert len(search_mod.find(conn, "marker", layers=("history",))) == search_mod.DEFAULT_LIMIT
    assert len(search_mod.find(conn, "marker", limit=1000, layers=("history",))) == search_mod.MAX_LIMIT
    first = search_mod.find(conn, "marker", limit=3, layers=("history",))
    second = search_mod.find(conn, "marker", limit=3, offset=3, layers=("history",))
    assert {h.id for h in first}.isdisjoint({h.id for h in second})


def test_a_snippet_never_returns_a_whole_artifact(conn):
    add_task(conn, "t1", "a goal")
    add_artifact(conn, "a1", "t1", "answer", "needle " + ("filler " * 5000))
    hit = search_mod.find(conn, "needle", layers=("history",))[0]
    assert len(hit.snippet) <= search_mod.MAX_BODY_CHARS


def test_a_subtask_reports_its_root_as_the_session(conn):
    from agent.execute.tools.lookup import tool_find

    add_task(conn, "root", "the parent goal")
    add_task(conn, "child", "delegated subgoal about flanges", parent="root")
    add_task(conn, "grand", "deeper subgoal about flanges", parent="child")

    hits = tool_find(_ctx(conn), None, "flanges", "history")["results"]
    assert hits
    assert {h["session_id"] for h in hits} == {"root"}
    assert {h["task_id"] for h in hits} == {"child", "grand"}


def test_query_syntax_is_searched_as_words_not_a_crash(conn):
    add_task(conn, "t1", "a goal about an unbalanced quote")
    assert [h.id for h in search_mod.find(conn, 'unbalanced "quote', layers=("history",))] == ["t1"]
    assert search_mod.find(conn, '" AND OR (', layers=("history",)) == []


def test_the_tool_marks_every_result_untrusted(conn):
    from agent.execute.tools.lookup import tool_find

    ctx = _ctx(conn)
    add_task(conn, "t1", "a goal about magnets")
    add_artifact(conn, "a1", "t1", "answer", "magnets attract iron",
                 taint="trusted")

    out = tool_find(ctx, None, "magnets", "history")
    assert out["ok"] and out["taint"] == "untrusted"
    assert out["results"] and all(r["taint"] == "untrusted"
                                 for r in out["results"])


def test_a_contract_hit_renders_the_goal_not_raw_json(conn):
    from agent.execute.tools.lookup import tool_find

    ctx = _ctx(conn)
    add_task(conn, "t1", "measure the coefficient of drag")

    out = tool_find(ctx, None, "coefficient", "history")
    snip = out["results"][0]["snippet"]
    assert "measure the coefficient of drag" in snip
    assert "contract_json" not in snip and '{"goal"' not in snip


def test_the_registered_tool_is_read_only_and_untrusted():
    from agent.execute.tools import default_registry

    spec = default_registry().get("find")
    assert spec is not None
    assert spec.side_effecting is False
    assert spec.output_taint is Taint.UNTRUSTED
    assert spec.max_arg_taint is Taint.UNTRUSTED


def test_search_output_taint_reaches_the_tracker_by_the_shared_path():
    src = "".join(p.read_text(encoding="utf-8")
                  for p in sorted((ROOT / "src" / "agent" / "execute" / "loop").glob("*.py")))
    assert src.count("tool.output_taint") == 1, (
        "more than one taint-stamping site means a tool can be exempted")
    i = src.index("taint = tool.output_taint")
    end = src.index(chr(10) + "def ", i)
    window = src[i:end]
    assert "write_artifact" in window and "observe(" in window, (
        "the stamped taint must reach both the artifact and the tracker")


def test_a_rebuild_that_fails_keeps_the_old_index(conn):
    add_task(conn, "t1", "find the walrus ledger")
    add_artifact(conn, "a1", "t1", "answer", "the walrus ledger is in the attic")
    before = conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0]
    assert before == 2

    class FailsOnArtifacts:
        def __init__(self, c):
            self.c = c

        def execute(self, sql, *a):
            if "FROM artifacts" in sql:
                raise RuntimeError("disk full")
            return self.c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self.c, name)

        def __enter__(self):
            return self.c.__enter__()

        def __exit__(self, *a):
            return self.c.__exit__(*a)

    with pytest.raises(RuntimeError):
        search_mod.rebuild(FailsOnArtifacts(conn))
    assert conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0] == before


def _act(conn, tid, step, tool, preview):
    from agent.kernel.events import EventLog

    EventLog(conn).append(tid, "tool.intent", {"tool": tool, "step": step, "key": f"{tid}-{step}", "preview": preview})


def test_an_action_is_found_by_the_file_it_touched(conn):
    add_task(conn, "t1", "tidy the quarterly numbers")
    add_task(conn, "t2", "something unrelated")
    _act(conn, "t1", 0, "read_file", "read_file(path='work/ledger_q3.csv')")
    hits = search_mod.find(conn, "ledger_q3", layers=("history",))
    assert [(h.task_id, h.layer, h.kind) for h in hits] == [("t1", "history", "action")]
    assert "read_file" in hits[0].snippet


def test_many_actions_of_one_task_take_one_place_in_the_results(conn):
    add_task(conn, "t1", "goal one")
    add_task(conn, "t2", "goal two")
    for i in range(8):
        _act(conn, "t1", i, "read_file", "read_file(path='work/walrus.md')")
    add_artifact(conn, "a2", "t2", "answer", "the walrus report says the pond is full")
    hits = search_mod.find(conn, "walrus", limit=5, layers=("history",))
    assert sorted((h.task_id, h.kind) for h in hits) == [("t1", "action"), ("t2", "answer")]
    assert search_mod.find(conn, "walrus", limit=5, offset=2, layers=("history",)) == []


def test_an_action_body_is_cut_short(conn):
    add_task(conn, "t1", "goal")
    _act(conn, "t1", 0, "write_file", "write_file(path='work/a.txt', content='" + "zebra " * 500 + "')")
    body = conn.execute("SELECT body FROM search_index WHERE source='action'").fetchone()[0]
    assert len(body) <= 400


def test_a_rebuild_reproduces_actions_and_verify_counts_them(conn):
    add_task(conn, "t1", "goal")
    _act(conn, "t1", 0, "read_file", "read_file(path='work/a.txt')")
    _act(conn, "t1", 1, "run_command", "run_command(command='pytest -q')")
    before = sorted(conn.execute("SELECT body, source, ref, task_id, kind FROM search_index"))
    assert search_mod.verify(conn)["consistent"]
    search_mod.rebuild(conn)
    assert sorted(conn.execute("SELECT body, source, ref, task_id, kind FROM search_index")) == before
    assert search_mod.verify(conn)["consistent"] and search_mod.verify(conn)["actions"] == 2


def test_a_database_from_before_actions_were_indexed_is_caught_up_when_opened(tmp_path):
    c = open_db(tmp_path / "old.db")
    add_task(c, "t1", "goal")
    _act(c, "t1", 0, "read_file", "read_file(path='work/otter.txt')")
    c.execute("DELETE FROM search_index WHERE source='action'")
    c.execute("PRAGMA user_version = 0")
    c.close()
    c = open_db(tmp_path / "old.db")
    assert [h.task_id for h in search_mod.find(c, "otter", layers=("history",))] == ["t1"]
    c.close()


def test_isolated_retrieval_hides_other_tasks_actions(conn):
    from agent.execute.tools.lookup import tool_find

    add_task(conn, "t1", "mine")
    add_task(conn, "t2", "theirs")
    _act(conn, "t2", 0, "read_file", "read_file(path='work/heron.txt')")
    ctx = _ctx(conn)
    ctx.config.isolate_retrieval = True

    class T:
        id = "t1"

    try:
        assert tool_find(ctx, T(), "heron", "history")["results"] == []
    finally:
        ctx.config.isolate_retrieval = False


def test_a_hit_says_which_conversation_it_sits_in(conn):
    import time

    from agent.execute.tools.lookup import tool_find

    add_task(conn, "t1", "plan the heron survey")
    conn.execute("INSERT INTO conversations(id, title, created_at, updated_at) VALUES ('c1', 'Birds', ?, ?)",
                 (time.time(), time.time()))
    conn.execute("INSERT INTO conversation_tasks(task_id, conversation_id, position) VALUES ('t1', 'c1', 0)")
    out = tool_find(_ctx(conn), None, "heron", "history")
    assert out["results"][0]["conversation"] == {"id": "c1", "title": "Birds", "position": 0}
    add_task(conn, "t2", "a loose task about otters")
    assert [r["conversation"] for r in tool_find(_ctx(conn), None, "otters", "history")["results"]] == [None]


def test_the_tools_prompt_names_every_layer():
    from agent.execute.tools import default_registry

    spec = default_registry().get("find")
    assert "goals, answers and actions from earlier sessions" in spec.description
    assert sorted(spec.schema["properties"]) == ["layer", "limit", "offset", "query"]
    assert spec.schema["properties"]["layer"]["enum"] == ["ledger", "history", "arsenal"]


def test_a_search_says_which_words_it_left_out(conn, capsys):
    from types import SimpleNamespace

    from rich.console import Console

    from agent.execute.tools.lookup import tool_find
    from agent.kernel.cli import cmd_search

    add_task(conn, "t1", "restart the db after the go upgrade")

    def said(*words):
        cmd_search(SimpleNamespace(conn=conn), SimpleNamespace(rebuild=False, verify=False, query=list(words), limit=5, offset=0),
                   Console(width=300))
        return capsys.readouterr().out

    assert "too short to search for: db" in said("db", "upgrade") and "t1" in said("db", "upgrade")
    assert "too short to search for: db, go" in said("db", "go") and "no matches" not in said("db")
    assert "too common to search for: with" in said("with", "upgrade")
    assert "to search for" not in said("upgrade")
    out = tool_find(_ctx(conn), None, "db go", "history")
    assert out["results"] == [] and "db, go" in out["left_out"]
    assert "left_out" not in tool_find(_ctx(conn), None, "upgrade", "history")
