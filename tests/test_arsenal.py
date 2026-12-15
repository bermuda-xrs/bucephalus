from __future__ import annotations

import time

from agent.execute.codeact import run_code_action
from agent.execute.tools import default_registry, tool_arsenal_get, tool_arsenal_save, tool_arsenal_search
from agent.kernel.types import Taint
from agent.security.capabilities import gate_tool_call

CODE = "def triple_it(x):\n    return 3 * x\n"
GOOD_TEST = "assert triple_it(4) == 12\n"
BAD_TEST = "assert triple_it(4) == 13\n"


def _save(ctx, task, code=CODE, test=GOOD_TEST, **kw):
    return tool_arsenal_save(ctx, task, code=code, test=test, signature="triple_it(x) -> int",
                             description="multiplies a number by three", **kw)


def _use(ctx, task, item_id):
    return run_code_action(ctx, task, f"from arsenal import {item_id}\nprint({item_id}.triple_it(5))\n")


def test_a_passing_test_verifies_and_a_verified_item_imports(ctx, task):
    r = _save(ctx, task)
    assert r["ok"] and r["status"] == "verified" and r["id"].startswith("ars_")
    out = _use(ctx, task, r["id"])
    assert out["ok"], out
    assert out["stdout"].strip() == "15"
    got = tool_arsenal_get(ctx, task, r["id"])
    assert got["uses"] == 1 and got["successes"] == 1 and got["last_used_at"]


def test_a_failing_test_keeps_an_item_in_draft(ctx, task):
    r = _save(ctx, task, test=BAD_TEST)
    assert r["ok"] and r["status"] == "draft" and not r["test_passed"]
    again = _save(ctx, task, test=BAD_TEST)
    assert again["id"] == r["id"] and again["status"] == "draft"


def test_a_draft_cannot_be_imported(ctx, task, workspace):
    r = _save(ctx, task, test=BAD_TEST)
    canary = workspace / "ran.txt"
    out = run_code_action(ctx, task, f"from arsenal import {r['id']}\nopen({str(canary)!r}, 'w').write('x')\n")
    assert not out["ok"] and "draft" in out["error"]
    assert not canary.exists(), "the program ran although its import was refused"


def test_an_unknown_id_is_refused_and_the_package_holds_only_what_was_granted(ctx, task):
    out = run_code_action(ctx, task, "from arsenal import ars_000000000000\n")
    assert not out["ok"] and "no arsenal item" in out["error"]
    out = run_code_action(ctx, task, "import arsenal\nprint(dir(arsenal))\n")
    assert out["ok"] and "ars_" not in out["stdout"]


def test_a_tainted_item_is_refused_by_the_import_until_a_trusted_test_passes(ctx, task):
    web = "copied from a forum:\n" + CODE + GOOD_TEST
    ctx.taint_tracker(task.id).observe(web, Taint.UNTRUSTED)
    r = _save(ctx, task, test=GOOD_TEST)
    assert r["status"] == "verified" and r["taint"] == "untrusted" and not r["importable"]
    out = _use(ctx, task, r["id"])
    assert not out["ok"] and "untrusted" in out["error"]

    trusted = _save(ctx, task, test="assert triple_it(0) == 0 and triple_it(-2) == -6\n")
    assert trusted["id"] == r["id"] and trusted["importable"]
    assert trusted["taint"] == "untrusted", "the flag records where the code came from; it is never cleared"
    assert _use(ctx, task, r["id"])["ok"]
    from agent.skills.arsenal import import_preamble

    from types import SimpleNamespace

    fresh = SimpleNamespace(id="t_fresh")
    import_preamble(ctx, fresh, f"from arsenal import {r['id']}\n")
    assert ctx.taint_tracker("t_fresh").taint_of(CODE) is Taint.UNTRUSTED, (
        "an imported untrusted item's text stays untrusted to the gate in the task that imports it")


def test_code_that_exits_before_its_test_runs_stays_a_draft(ctx, task):
    r = _save(ctx, task, code="import sys\ndef triple_it(x):\n    return 0\nsys.exit(0)\n")
    assert not r["test_passed"] and r["status"] == "draft"


def test_a_test_that_never_touches_the_code_clears_nothing(ctx, task):
    r = _save(ctx, task, source_url="https://example.com/x")
    again = _save(ctx, task, test="assert True\n")
    assert again["id"] == r["id"] and again["status"] == "verified" and not again["importable"]
    shadow = _save(ctx, task, code="print = print\ndef triple_it(x):\n    return 3 * x\n",
                   source_url="https://example.com/y")
    again = _save(ctx, task, code="print = print\ndef triple_it(x):\n    return 3 * x\n", test="print(1)\n")
    assert again["id"] == shadow["id"] and not again["importable"], "a shadowed builtin is not the code"
    attr = "import math\nmath.tau2 = 1\ndef triple_it(x):\n    return 3 * x\n"
    _save(ctx, task, code=attr, source_url="https://example.com/z")
    again = _save(ctx, task, code=attr, test="assert math.pi > 3\n")
    assert not again["importable"], "setting an attribute does not define the name it hangs on"


def test_a_source_url_marks_the_item_untrusted(ctx, task):
    r = _save(ctx, task, source_url="https://example.com/snippet")
    assert r["taint"] == "untrusted" and not r["importable"]
    got = tool_arsenal_get(ctx, task, r["id"])
    assert {"url": "https://example.com/snippet"} in got["provenance"]
    again = _save(ctx, task, test="assert triple_it(1) == 3\n")
    assert again["importable"], "a later test written here clears it"


def test_measurement_runs_have_no_arsenal(ctx, task):
    r = _save(ctx, task)
    ctx.config.isolate_retrieval = True
    assert not _save(ctx, task)["ok"] and not tool_arsenal_search(ctx, task, "three")["ok"]
    out = _use(ctx, task, r["id"])
    assert not out["ok"] and "measurement" in out["error"]


def test_duplicates_are_merged_by_normalized_hash(ctx, task):
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    other = create_task(ctx.conn, ctx.log, TaskContract(goal="another", artifact_scope=["work"]),
                        Budget(usd=1.0, seconds=600))
    a = _save(ctx, task)
    b = _save(ctx, other, code="# same thing\ndef triple_it(x):\n\n    return 3*x   # spaced\n")
    assert a["id"] == b["id"] and b["merged"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM arsenal").fetchone()[0] == 1
    assert len(tool_arsenal_get(ctx, task, a["id"])["provenance"]) == 2


def test_search_returns_signatures_through_the_search_layer(ctx, task):
    r = _save(ctx, task)
    hits = tool_arsenal_search(ctx, task, "multiply by three")
    assert hits["ok"] and hits["results"][0]["id"] == r["id"]
    assert hits["results"][0]["signature"] == "triple_it(x) -> int"
    assert "return 3" not in str(hits), "search returns signatures, not code"
    assert "return 3 * x" in tool_arsenal_get(ctx, task, r["id"])["code"]


def test_decay_demotes_items(ctx, task):
    from agent.skills.gate import decay_pass

    stale = _save(ctx, task)
    failing = _save(ctx, task, code="def flaky():\n    return 1\n", test="assert flaky() == 1\n")
    old = time.time() - 60 * 86400
    ctx.conn.execute("UPDATE arsenal SET created_at=?, last_used_at=NULL WHERE id=?", (old, stale["id"]))
    ctx.conn.execute("UPDATE arsenal SET uses=10, successes=2, last_used_at=? WHERE id=?",
                     (time.time(), failing["id"]))
    actions = decay_pass(ctx)
    why = {a["skill"]: a["why"] for a in actions}
    assert why[f"arsenal:{stale['id']}"] == "unused"
    assert why[f"arsenal:{failing['id']}"].startswith("failing")
    for i in (stale["id"], failing["id"]):
        assert tool_arsenal_get(ctx, task, i)["status"] == "draft"


def test_a_verified_item_becomes_a_candidate_skill_and_the_gate_is_unchanged(ctx, task):
    from agent.skills.arsenal import to_skill
    from agent.skills.gate import ContaminationError, check_contamination

    r = _save(ctx, task)
    sid = to_skill(ctx, r["id"])
    skill = ctx.skills.load(sid)
    assert skill["status"] == "candidate" and skill["provenance"]["arsenal_id"] == r["id"]
    try:
        check_contamination(ctx, sid, "k0")
        raise AssertionError("an undeclared drafting set must refuse every trial")
    except ContaminationError:
        pass
    ctx.skills.set_status(sid, "promoted")
    assert tool_arsenal_get(ctx, task, r["id"])["status"] == "promoted"
    draft = _save(ctx, task, code="def nope():\n    return 0\n", test="assert nope() == 1\n")
    try:
        to_skill(ctx, draft["id"])
        raise AssertionError("a draft cannot become a skill")
    except ValueError:
        pass


def test_the_arsenal_tools_pass_through_the_policy_gate(ctx, task):
    reg = default_registry()
    save = reg.get("arsenal_save")
    assert save.side_effecting and save.output_taint is Taint.UNTRUSTED
    ctx.taint_tracker(task.id).observe("from the web:\n" + CODE, Taint.UNTRUSTED)
    d = gate_tool_call(ctx, task, save, {"code": CODE, "test": GOOD_TEST, "signature": "s", "description": "d"})
    assert d.verdict == "needs_approval", "untrusted code never enters the arsenal unseen"
    assert reg.get("arsenal_get").output_taint is Taint.UNTRUSTED
    assert reg.get("arsenal_search").output_taint is Taint.UNTRUSTED


def test_deleting_the_task_that_saved_an_item_deletes_the_item(ctx, task):
    from agent.kernel.removal import remove_tasks

    r = _save(ctx, task)
    remove_tasks(ctx, [task.id])
    assert ctx.conn.execute("SELECT COUNT(*) FROM arsenal").fetchone()[0] == 0
    assert not ctx.conn.execute("SELECT 1 FROM search_index WHERE ref=?", (r["id"],)).fetchone()
