from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.assure.judge import JUDGE_PREFIX
from agent.execute.loop import run_task
from agent.kernel.db import open_db
from agent.kernel.tasks import create_task, load_task
from agent.kernel.types import Budget, TaskContract
from agent.skills import gate
from agent.skills.gate import evaluate_skill, decay_pass
from agent.skills.store import SkillStore
from agent.userdata.store import SuiteTask
from agent.workspace import UnsafeScope, reset_workspace
from conftest import make_dir_link

ROOT = Path(__file__).resolve().parents[1]
MAGIC = "MAGIC_PROCEDURE_v1"
SKILL = f"# checked value\n\n## procedure\nReturn the value ({MAGIC}).\n"
SCHEMA = {"type": "object", "required": ["value"], "properties": {"value": {"type": "integer"}}}
RIGHT, WRONG = '<final>{"value": 42}</final>', '<final>{"note": "wrong shape"}</final>'


def _suite(n=12, **marks):
    return [{"key": f"k{i}", "goal": f"[k{i}] produce the checked value", "success_criterion": "json_schema",
             "output_schema": SCHEMA, "artifact_scope": [f"work/k{i}"], **marks.get(f"k{i}", {})} for i in range(n)]


@pytest.fixture
def bench(ctx, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    spec = importlib.util.spec_from_file_location("bench_run_measure", ROOT / "bench" / "run.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "open_measurement", lambda *a, **k: ctx)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(ctx, "close", lambda: None)
    ctx.config.limits.max_steps = 1
    ctx.config.gate.min_paired_trials, ctx.config.gate.min_discordant_pairs = 12, 10

    def paired(sid, suite, **kw):
        monkeypatch.setattr(mod, "load_suite", lambda spec, ctx=None: suite)
        code = mod.cmd_paired(SimpleNamespace(**{
            "config": "config.yaml", "profile": None, "suite": "s", "split": None, "skill_id": sid,
            "out": str(tmp_path / "report.json"), "resume": False, "auto_review": False, **kw}))
        return code, capsys.readouterr().out

    return paired


def _candidate(ctx, body=SKILL):
    return ctx.skills.store("checked", body, {"applies_when": "produce the checked value"}, {"drafted_from": []})


def _answers(ctx, skill, control=lambda key: False):
    calls = []

    def respond(prefix, tail):
        key = next(k for k in (f"k{i}" for i in range(99)) if f"[{k}]" in prefix)
        calls.append(key)
        return RIGHT if (skill if MAGIC in prefix else control)(key) else WRONG

    ctx.backends["cloud"]._responder = respond  # noqa: SLF001
    return calls


def test_a_skill_that_breaks_a_protected_task_is_not_promoted_in_any_client(ctx, bench):
    from fastapi.testclient import TestClient
    from rich.console import Console

    from agent.control.server import create_app
    from agent.skills.cli import cmd_skills

    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: k != "k0", control=lambda k: k == "k0")
    code, out = bench(sid, _suite(k0={"catastrophic": True}))
    assert code == 0 and "catastrophic regression on k0" in out, out

    args = SimpleNamespace(declare_drafted_from=None, from_arsenal=None, add=None, gate=sid, yes=True, decay=False)
    with open(os.devnull, "w", encoding="utf-8") as sink:
        cmd_skills(ctx, args, Console(file=sink))
    assert ctx.skills.load(sid)["status"] == "candidate"

    app = create_app(ctx)
    web = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    assert web.get(f"/gate/{sid}").json()["verdict"] == "reject"


def _record(ctx, sid, key, control, skill):
    for arm, won in (("control", control), ("skill", skill)):
        ctx.conn.execute("INSERT INTO skill_trials(skill_id,task_key,arm,success,score,paid_tokens,free_tokens,wall_ms,"
                         "created_at) VALUES (?,?,?,?,?,0,0,0,?)", (sid, key, arm, won, won, time.time()))


def test_trials_stored_before_the_marks_were_kept_still_honour_a_stored_suites_marks(ctx):
    sid = _candidate(ctx)
    for i in range(30):
        _record(ctx, sid, f"k{i}", int(i == 0), int(0 < i < 20))
    assert evaluate_skill(ctx, sid).verdict == "promote"
    s = ctx.userdata.create_suite("mine")
    ctx.userdata.upsert_task(s.id, SuiteTask("k0", "g", "json_schema", SCHEMA, catastrophic=True))
    assert "catastrophic" in evaluate_skill(ctx, sid).reason


def test_running_the_trials_again_does_not_give_a_skill_a_second_chance(ctx, bench):
    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: False)
    bench(sid, _suite())
    first = evaluate_skill(ctx, sid)
    calls = _answers(ctx, skill=lambda k: True)
    bench(sid, _suite())
    assert evaluate_skill(ctx, sid) == first and first.verdict != "promote"
    assert calls == [], "a trial with a result was run again"

    better = _candidate(ctx, SKILL + "Check it twice.\n")
    bench(better, _suite())
    assert evaluate_skill(ctx, better).verdict == "promote", "a new version starts fresh"


def test_of_results_repeated_in_an_older_database_the_first_one_counts(ctx):
    sid = _candidate(ctx)
    for skill in (0, 1):
        for i in range(30):
            _record(ctx, sid, f"k{i}", 0, skill)
    d = evaluate_skill(ctx, sid)
    assert d.verdict != "promote" and d.detail["b"] == 0


def test_more_tasks_cannot_be_added_to_the_trials_of_a_version(ctx, bench):
    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: False)
    bench(sid, _suite(12))
    calls = _answers(ctx, skill=lambda k: True)
    code, out = bench(sid, _suite(40))
    assert code == 2 and "k12" in out and "new version" in out
    assert calls == []


def test_a_half_run_set_of_trials_has_no_verdict_until_it_is_completed(ctx, bench):
    ctx.config.gate.min_paired_trials = 10
    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: True)
    respond = ctx.backends["cloud"]._responder  # noqa: SLF001

    def crashes_on_the_last(prefix, tail):
        if "[k11]" in prefix:
            raise RuntimeError("the connection broke")
        return respond(prefix, tail)

    ctx.backends["cloud"]._responder = crashes_on_the_last  # noqa: SLF001
    _, out = bench(sid, _suite())
    d = evaluate_skill(ctx, sid)
    assert d.verdict == "insufficient" and "k11" in d.reason, d
    assert "k11" in out and "SKIPPED" in out

    calls = _answers(ctx, skill=lambda k: True)
    bench(sid, _suite())
    assert set(calls) == {"k11"}, "only the trial that never ran is run"
    assert evaluate_skill(ctx, sid).verdict == "promote"


def test_a_trial_stopped_by_a_plan_limit_is_not_a_result(ctx, bench):
    from agent.models.base import PlanLimit

    sid = _candidate(ctx)

    def limited(prefix, tail):
        raise PlanLimit("5-hour limit reached")

    ctx.backends["cloud"].cfg.kind = "claude_cli"
    ctx.backends["cloud"]._responder = limited  # noqa: SLF001
    bench(sid, _suite(1))
    assert ctx.conn.execute("SELECT COUNT(*) FROM skill_trials").fetchone()[0] == 0


def test_a_trial_that_had_no_budget_to_start_is_not_a_result_but_one_that_spent_it_is(ctx, bench):
    assert ctx.backends["cloud"].cfg.billing == "api"
    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: True)
    bench(sid, _suite(2, k0={"budget_usd": 0.0}, k1={"budget_usd": 1e-9}))
    assert ctx.conn.execute("SELECT DISTINCT task_key FROM skill_trials").fetchall() == [("k1",)]


def _promoted(ctx):
    sid = _candidate(ctx)
    ctx.skills.set_status(sid, "promoted")
    for i in range(10):
        _record(ctx, sid, f"k{i}", 0, 1)
    return sid


def test_one_failed_use_does_not_demote_a_skill_but_five_uses_can(ctx, task):
    sid = _promoted(ctx)
    for n in range(1, 5):
        ctx.skills.record_invocation(sid, task.id, False)
        assert decay_pass(ctx) == [], f"demoted after {n} use(s)"
    ctx.skills.record_invocation(sid, task.id, False)
    assert [a["action"] for a in decay_pass(ctx)] == ["demoted"]


def test_a_skill_with_windows_line_endings_is_loaded_after_it_is_stored(ctx):
    sid = _candidate(ctx, SKILL.replace("\n", "\r\n"))
    assert ctx.skills.load(sid)["body"] == SKILL
    with pytest.raises(ValueError, match="already stored"):
        _candidate(ctx)


def test_front_matter_with_windows_line_endings_is_read():
    from agent.skills.store import split_skill_file

    text = "---\nname: unit\ndescription: converting units\n---\n# unit\n\nUse SI.\n"
    assert split_skill_file(text.replace("\n", "\r\n")) == split_skill_file(text)
    assert split_skill_file(text)[0]["name"] == "unit"


@pytest.mark.parametrize("damage", [b"# something else\n", b"\xff\xfe\x00 not text"])
def test_a_damaged_skill_is_left_out_and_the_user_is_told_and_the_task_goes_on(ctx, damage):
    from agent import retries

    sid = _promoted(ctx)
    good = ctx.skills.store("other", "# other\n\nproduce it well\n", {"applies_when": "produce the checked value"}, {},
                            status="promoted")
    (ctx.skills.root / sid / "SKILL.md").write_bytes(damage)
    ctx.backends["cloud"]._responder = lambda prefix, tail: RIGHT  # noqa: SLF001
    t = create_task(ctx.conn, ctx.log, TaskContract(
        goal="produce the checked value", success_criterion="json_schema", output_schema=SCHEMA,
        artifact_scope=["work"]), Budget(usd=1.0, seconds=600))
    assert run_task(ctx, t.id).status == "done" and load_task(ctx.conn, t.id).status.value == "done"
    assert [s["id"] for s in ctx.freeze_skills(t)] == [good]
    told = [r for r in retries.recent(ctx, 0) if r["kind"] == "skill.trouble"]
    assert len(told) == 1 and "'checked'" in told[0]["text"] and told[0]["task_id"] == t.id


def test_a_damaged_skill_does_not_stop_the_decay_of_the_others(ctx):
    sid = _promoted(ctx)
    old = ctx.skills.store("zz-unused", "# zz\n\nunused\n", {}, {}, status="promoted")
    ctx.conn.execute("UPDATE skills SET created_at=created_at-40*86400 WHERE id=?", (old,))
    (ctx.skills.root / sid / "SKILL.md").write_text("changed", encoding="utf-8")
    assert "zz-unused" in [a["skill"] for a in decay_pass(ctx)]


@pytest.mark.parametrize("verdict,rate", [("pass", 1.0), ("fail", 0.0)])
def test_with_the_judge_on_each_attempt_counts_once(ctx, verdict, rate):
    judged = json.dumps({"verdict": verdict, "reasons": [{"check": "contains_all", "why": "w"}]})
    ctx.backends["cloud"]._responder = (  # noqa: SLF001
        lambda prefix, tail: judged if prefix == JUDGE_PREFIX else '<final>"the word is x"</final>')
    ctx.config.autonomy.judge = True
    ctx.config.limits.max_steps = 1
    t = create_task(ctx.conn, ctx.log, TaskContract(
        goal="say x", success_criterion="contains_all", artifact_scope=["work"],
        output_schema={"x-contains": ["x"]}), Budget(usd=1.0, seconds=600))
    run_task(ctx, t.id)
    assert ctx.log.count(t.id, "verify.passed") >= 1
    assert ctx.telemetry.metrics(t.id).verifier_pass_rate == rate


@pytest.fixture
def linked(tmp_path):
    root, kept = tmp_path / "root", tmp_path / "root" / "mine"
    outside = tmp_path / "outside"
    for d in (root / "work" / "E01", kept / "E01", outside / "E01"):
        d.mkdir(parents=True)
    for d in (kept, outside):
        (d / "a.txt").write_text("a", encoding="utf-8")
        (d / "E01" / "b.txt").write_text("b", encoding="utf-8")

    def link(at, to):
        if not make_dir_link(at, to):
            pytest.skip("cannot make a folder link here")

    def intact():
        return all((d / "a.txt").read_text() == "a" and (d / "E01" / "b.txt").read_text() == "b"
                   and len(list(d.rglob("*"))) == 3 for d in (kept, outside))

    return SimpleNamespace(root=root, kept=kept, outside=outside, link=link, intact=intact)


@pytest.mark.parametrize("where", ["kept", "outside"])
def test_a_reset_removes_a_folder_link_and_not_what_it_points_to(linked, where):
    deep = linked.root / "work" / "E01" / "deep"
    deep.mkdir()
    linked.link(deep / "ln", getattr(linked, where))
    (deep / "stale.txt").write_text("x", encoding="utf-8")
    reset_workspace(linked.root, ["work/E01"], {"work/E01/deep/ln/a.txt": "fresh"})
    assert linked.intact(), "the reset reached through the link"
    assert not (deep / "stale.txt").exists() and (deep / "ln" / "a.txt").read_text() == "fresh"


@pytest.mark.parametrize("where", ["kept", "outside"])
def test_a_scope_that_is_itself_a_link_is_replaced_and_its_target_is_kept(linked, where):
    (linked.root / "work" / "E01").rmdir()
    linked.link(linked.root / "work" / "E01", getattr(linked, where))
    reset_workspace(linked.root, ["work/E01"], {"work/E01/a.txt": "fresh"})
    assert linked.intact(), "the reset reached through the link"
    assert (linked.root / "work" / "E01" / "a.txt").read_text() == "fresh"


@pytest.mark.parametrize("scope", ["work/E01", "work/x/../E01", "work/E01/deeper"])
@pytest.mark.parametrize("where", ["kept", "outside"])
def test_a_reset_refuses_a_path_with_a_link_in_the_middle(linked, where, scope):
    (linked.root / "work" / "E01").rmdir()
    (linked.root / "work").rmdir()
    linked.link(linked.root / "work", getattr(linked, where))
    with pytest.raises(UnsafeScope, match="link"):
        reset_workspace(linked.root, [scope], {})
    assert linked.intact()


def test_a_fixture_is_not_written_through_a_link_outside_the_scope(linked):
    linked.link(linked.root / "data", linked.kept)
    stale = linked.root / "work" / "E01" / "stale.txt"
    stale.write_text("x", encoding="utf-8")
    with pytest.raises(UnsafeScope, match="link"):
        reset_workspace(linked.root, ["work/E01"], {"data/a.txt": "overwritten"})
    assert linked.intact() and stale.exists(), "a refused reset changes nothing"


def test_a_reset_removes_a_file_link_and_not_the_file(linked):
    ln = linked.root / "work" / "E01" / "answer.txt"
    try:
        os.symlink(linked.outside / "a.txt", ln)
    except OSError:
        pytest.skip("cannot make a file link here")
    reset_workspace(linked.root, ["work/E01"], {"work/E01/answer.txt": "fresh"})
    assert linked.intact() and not ln.is_symlink() and ln.read_text() == "fresh"


def test_protected_folders_are_refused_in_any_letter_case(linked):
    (linked.root / "src").mkdir()
    (linked.root / "src" / "keep.py").write_text("x", encoding="utf-8")
    with pytest.raises(UnsafeScope):
        reset_workspace(linked.root, ["SRC"], {})
    assert (linked.root / "src" / "keep.py").exists()


def test_skills_stored_at_once_over_two_connections_each_get_a_version(tmp_path):
    db, n = tmp_path / "s.db", 25
    open_db(db).close()
    start, errors = threading.Barrier(2), []

    def store(who):
        conn = open_db(db)
        try:
            s = SkillStore(conn, tmp_path / "skills")
            start.wait(30)
            for i in range(n):
                s.store("same", f"# {who} {i}\n", {}, {})
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=store, args=(w,)) for w in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    conn = open_db(db)
    versions = [r[0] for r in conn.execute("SELECT version FROM skills ORDER BY version")]
    conn.close()
    assert errors == [] and versions == list(range(1, 2 * n + 1))


def test_a_version_that_is_taken_is_refused_and_the_skill_that_has_it_is_kept(ctx):
    first = ctx.skills.store("same", "# one\n", {}, {}, version=3)
    with pytest.raises(ValueError, match="v3"):
        ctx.skills.store("same", "# two\n", {}, {}, version=3)
    assert ctx.skills.load(first)["version"] == 3


def test_paired_trials_use_the_budget_the_suite_gives_a_task(ctx, bench):
    sid = _candidate(ctx)
    _answers(ctx, skill=lambda k: True)
    bench(sid, _suite(2, k0={"budget_usd": 0.07, "budget_seconds": 77}))
    given = {(json.loads(c)["goal"][:4], json.loads(b)["usd"], json.loads(b)["seconds"])
             for c, b in ctx.conn.execute("SELECT contract_json, budget_json FROM tasks")}
    limits = ctx.config.limits
    assert given == {("[k0]", 0.07, 77),
                     ("[k1]", limits.default_task_budget_usd, limits.default_task_budget_seconds)}


def _spec_file(folder, key, **kw):
    folder.mkdir(exist_ok=True)
    (folder / f"{key}.json").write_text(json.dumps({
        "key": key, "goal": "new goal", "success_criterion": "json_schema", "output_schema": SCHEMA, **kw}), encoding="utf-8")


def test_a_suite_import_that_breaks_halfway_leaves_nothing_behind(ctx, tmp_path):
    folder = tmp_path / "suite"
    _spec_file(folder, "a")
    _spec_file(folder, "b", budget_usd=[1])
    with pytest.raises(Exception):  # noqa: B017 - whatever breaks it, nothing may stay
        ctx.userdata.import_suite_from_dir("fresh", folder)
    assert ctx.userdata.list_suites() == []

    s = ctx.userdata.create_suite("mine")
    ctx.userdata.upsert_task(s.id, SuiteTask("a", "old goal", "json_schema", SCHEMA))
    with pytest.raises(Exception):  # noqa: B017
        ctx.userdata.import_suite_from_dir("mine", folder)
    assert [(t.task_key, t.goal) for t in ctx.userdata.get_suite(s.id).tasks] == [("a", "old goal")]


def test_trials_of_another_skill_are_no_uses_of_a_promoted_one(ctx, workspace):
    sid = _promoted(ctx)
    new = ctx.skills.store("other", "# other\n\nproduce it\n", {}, {"drafted_from": []}, status="candidate")
    ctx.config.limits.max_steps = 1
    for i in range(3):
        gate.run_paired_trial(ctx, new, gate.TaskSpec(key=f"hard{i}", goal="hard", success_criterion="file_exists:work/never.txt",
                                                      artifact_scope=["work"]))
    assert ctx.conn.execute("SELECT COUNT(*) FROM skill_trials WHERE skill_id=?", (new,)).fetchone()[0] == 6
    assert decay_pass(ctx) == [] and ctx.skills.load(sid)["status"] == "promoted"


def test_an_unused_skill_is_dropped_only_when_it_was_accepted_long_enough_ago(ctx, monkeypatch):
    from agent.skills import store

    sid = _candidate(ctx)
    ctx.conn.execute("UPDATE skills SET created_at=created_at-90*86400 WHERE id=?", (sid,))
    ctx.skills.set_status(sid, "promoted")
    assert decay_pass(ctx) == [], "accepted today"
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now - 31 * 86400)
    ctx.skills.set_status(sid, "promoted")
    monkeypatch.undo()
    assert [a["why"] for a in decay_pass(ctx)] == ["unused"]


def test_adding_a_stored_skill_again_says_that_it_is_there(ctx, tmp_path):
    from io import StringIO
    from types import SimpleNamespace

    from rich.console import Console

    from agent.skills.cli import cmd_skills

    f = tmp_path / "S.md"
    f.write_text("# a\n", encoding="utf-8")
    args = SimpleNamespace(declare_drafted_from=None, from_arsenal=None, add=str(f), name="[a]", when=None, drafted_from="none",
                           gate=None, yes=False, decay=False)
    out = Console(file=StringIO(), width=300)
    assert cmd_skills(ctx, args, out) == 0
    assert cmd_skills(ctx, args, out) == 1
    assert "already stored as '[a]'" in out.file.getvalue()
