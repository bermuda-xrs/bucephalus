from __future__ import annotations

import json

import agent.execute.loop.session as loop
from agent.execute.tools import default_registry
from agent.execute.tools.lookup import tool_expand, tool_find
from agent.kernel import search as search_mod
from agent.kernel.types import Taint
from agent.ledger.artifacts import remember, write_artifact
from agent.ledger.compact import compact
from agent.ledger.entries import LedgerEntry

NEEDLE = "the vault combination is zanzibar-4471"


def _entries(ctx, task):
    aid = write_artifact(ctx.conn, task.id, "tool_output", "early output " + NEEDLE, Taint.UNTRUSTED, {})
    return [LedgerEntry.observation("early output " + NEEDLE, artifact_id=aid),
            LedgerEntry.note("an inline note about quasars " * 40),
            *[LedgerEntry.observation(f"filler {i} " * 200) for i in range(6)],
            LedgerEntry.observation("latest")]


def test_tombstone_ids_round_trip_through_fold_and_seed(ctx, task):
    entries = _entries(ctx, task)
    kept = {}

    def keep(e):
        kept[remember(ctx.conn, task.id, e)] = e
        return next(k for k, v in kept.items() if v is e)

    out = compact(entries, target_tokens=60, remember=keep)
    replaced = [i for e in out if e.kind == "tombstone" for i in e.replaces]
    assert replaced and sorted(replaced) == sorted(kept)
    assert entries[0].artifact_id in replaced, "an observation's id is its artifact"
    for i in replaced:
        assert tool_expand(ctx, task, i)["content"].startswith(kept[i].content[:40])

    again = compact(out + [LedgerEntry.observation(f"more {i} " * 300) for i in range(8)],
                    target_tokens=60, remember=keep)
    assert set(replaced) <= {i for e in again if e.kind == "tombstone" for i in e.replaces}, (
        "folding tombstones into the index keeps every id")

    rec = loop._seed_record(ctx, task, again)
    ctx.log.append(task.id, "task.park_seed", rec)
    back = loop._restore_park_seed(ctx, task, [])
    assert [e.replaces for e in back if e.kind == "tombstone"] == \
        [e.replaces for e in again if e.kind == "tombstone"]


def test_find_in_the_ledger_finds_the_full_ledger_with_short_snippets_and_original_taint(ctx, task):
    aid = write_artifact(ctx.conn, task.id, "tool_output", ("noise " * 400) + NEEDLE, Taint.UNTRUSTED, {})
    tid = remember(ctx.conn, task.id, LedgerEntry.note("we decided zanzibar is the codename"))
    r = tool_find(ctx, task, "zanzibar", "ledger", limit=5)
    assert r["ok"]
    got = {h["id"]: h for h in r["results"]}
    assert set(got) == {aid, tid}
    assert got[aid]["taint"] == "untrusted" and got[tid]["taint"] == "trusted"
    assert all(len(h["snippet"]) < 400 for h in r["results"])
    assert not tool_find(ctx, task, "zanzibar", "history")["results"], (
        "the history layer still never returns tool output")


def test_the_ledger_layer_stays_inside_its_own_task(ctx, task):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    other = create_task(ctx.conn, ctx.log, TaskContract(goal="other", artifact_scope=["work"]),
                        Budget(usd=1.0, seconds=60))
    write_artifact(ctx.conn, other.id, "tool_output", NEEDLE, Taint.UNTRUSTED, {})
    assert tool_find(ctx, task, "zanzibar", "ledger")["results"] == []


def test_expand_respects_taint_and_size(ctx, task):
    big = "".join(f"line {i} " for i in range(5000)) + NEEDLE
    aid = write_artifact(ctx.conn, task.id, "tool_output", big, Taint.UNTRUSTED, {})
    first = tool_expand(ctx, task, aid)
    assert first["ok"] and first["taint"] == "untrusted"
    assert len(first["content"]) <= 4000 and first["pages"] > 1
    last = tool_expand(ctx, task, aid, page=first["pages"] - 1)
    assert last["content"].endswith(NEEDLE)
    spec = default_registry().get("expand")
    assert spec.output_taint is Taint.UNTRUSTED and default_registry().get("find").output_taint is Taint.UNTRUSTED
    assert not tool_expand(ctx, task, "nope")["ok"]


def test_tool_output_is_in_the_ledger_layer_only(ctx, task):
    write_artifact(ctx.conn, task.id, "tool_output", NEEDLE, Taint.UNTRUSTED, {})
    assert not search_mod.find(ctx.conn, "zanzibar", layers=("history",))
    search_mod.rebuild(ctx.conn)
    assert search_mod.find(ctx.conn, "zanzibar", layers=("ledger",))
    assert search_mod.verify(ctx.conn)["consistent"]


def test_an_unknown_layer_is_refused_not_searched(ctx, task):
    r = tool_find(ctx, task, "zanzibar", "everything")
    assert not r["ok"] and "ledger" in r["error"] and "history" in r["error"] and "arsenal" in r["error"]


def test_a_ledger_find_without_a_task_finds_nothing(ctx, task):
    write_artifact(ctx.conn, task.id, "tool_output", NEEDLE, Taint.UNTRUSTED, {})
    assert tool_find(ctx, None, "zanzibar", "ledger")["results"] == []


def test_seed_without_replaces_still_loads(ctx, task):
    payload = json.dumps([{"kind": "tombstone", "content": "x", "artifact_id": None, "taint": "trusted",
                           "pinned": False, "label": "", "exact_strings": []}])
    aid = write_artifact(ctx.conn, task.id, "park_seed", payload, Taint.TRUSTED, {})
    from agent.kernel.events import sha256_hex
    ctx.log.append(task.id, "task.park_seed", {"artifact": aid, "sha256": sha256_hex(payload), "entries": 1})
    assert loop._restore_park_seed(ctx, task, [])[0].replaces == []
