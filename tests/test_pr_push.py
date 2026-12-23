# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import sys

import pytest

from agent.github import checks, client, runner
from agent.channel.telegram import FakeTransport, TelegramBot, allow_sender
from agent.execute.tools.outward import tool_pr_push
from agent.github.pr import pr_push
from agent.gitmode import GitModeError
from agent.kernel.tasks import create_task, load_task
from agent.kernel.types import Budget, TaskContract
from agent.security.capabilities import gate_tool_call
from agent.security.origin import GITHUB
from test_pr_open import _committed, _git, repo  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FAKE_GH = r'''
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1] == "api":
    sys.exit(1)
if sys.argv[1:3] == ["pr", "list"]:
    url = os.environ.get("FAKE_GH_EXISTING")
    print(json.dumps([{"url": url, "isCrossRepository": False}] if url else []))
    sys.exit(0)
print("https://github.example/o/r/pull/8")
'''


@pytest.fixture
def gh(tmp_path, monkeypatch):
    fake = tmp_path / "fake_gh2.py"
    fake.write_text(FAKE_GH, encoding="utf-8")
    log = tmp_path / "gh2.log"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.delenv("FAKE_GH_EXISTING", raising=False)
    monkeypatch.setattr(client, "GH", (sys.executable, str(fake)))

    def calls():
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    calls.client = client.Gh(exe=(sys.executable, str(fake)))
    return calls


@pytest.fixture
def watchers(monkeypatch):
    started = []
    monkeypatch.setattr(checks, "start_watcher", lambda ctx, tid, branch, *a, **k: started.append((tid, branch)))
    return started


def gtask(ctx, actor="alice"):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="fix issue 5", artifact_scope=["work"]),
                    Budget(usd=1.0, seconds=600), origin=GITHUB)
    ctx.log.append(t.id, "github.event", {"actor": actor, "kind": "assigned", "repo": "o/r"})
    return t


def pushes(root, remote):
    return _git(remote, "for-each-ref", "--format=%(refname)")


@pytest.mark.parametrize("kw", [{"branch": "main"}, {"branch": "bucephalus/other"}, {"remote": "upstream"},
                                {"force": True}, {"branch": "+bucephalus/x"}])
def test_pr_push_refuses_any_other_ref_force_or_remote(ctx, kw):
    t = gtask(ctx)
    kw = {k: (v.replace("x", t.id) if isinstance(v, str) else v) for k, v in kw.items()}
    out = tool_pr_push(ctx, t, **kw)
    assert out["ok"] is False


def test_pr_push_refuses_a_task_not_started_from_github(ctx, task):
    with pytest.raises(GitModeError, match="github"):
        pr_push(ctx, task, client.Gh())
    assert tool_pr_push(ctx, task)["ok"] is False


def test_auto_pushes_only_its_branch_opens_a_draft_and_starts_the_watcher(ctx, repo, gh, watchers):
    root, remote = repo
    t = gtask(ctx)
    branch = _committed(ctx, t, root)
    out = pr_push(ctx, t, gh.client)
    assert out["url"] == "https://github.example/o/r/pull/8"
    assert f"refs/heads/{branch}" in pushes(root, remote) and "refs/heads/main" in pushes(root, remote)
    create = next(c for c in gh() if c[:2] == ["pr", "create"])
    assert "--draft" in create and branch in create
    assert watchers == [(t.id, branch)]
    assert out["who"]["push_approved_by"].startswith("auto (setting github.mode")
    assert out["who"]["github_actor"] == "alice"


def test_an_existing_pr_is_updated_not_opened_again(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    monkeypatch.setenv("FAKE_GH_EXISTING", "https://github.example/o/r/pull/3")
    t = gtask(ctx)
    _committed(ctx, t, root)
    assert pr_push(ctx, t, gh.client)["url"] == "https://github.example/o/r/pull/3"
    assert not any(c[:2] == ["pr", "create"] for c in gh())


def test_a_workflow_diff_is_refused(ctx, repo, gh, watchers):
    root, _ = repo
    t = gtask(ctx)
    t = load_task(ctx.conn, t.id)
    t.contract.artifact_scope = [".github", "work"]
    ctx.conn.execute("UPDATE tasks SET contract_json=? WHERE id=?", (t.contract.model_dump_json(), t.id))
    _committed(ctx, t, root, ".github/workflows/ci.yml")
    with pytest.raises(GitModeError, match="workflows"):
        pr_push(ctx, t, gh.client)


def test_auto_mode_run_pushes_after_a_finished_task(ctx, repo, gh, watchers, monkeypatch):
    import agent.execute.loop as loop

    root, _ = repo
    gtask(ctx)

    def fake_run(ctx_, tid):
        _committed(ctx_, load_task(ctx_.conn, tid), root)
        ctx_.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        return loop.TaskResult(task_id=tid, status="done")

    monkeypatch.setattr(loop, "run_task", fake_run)
    out = runner.run_pending(ctx, gh.client)
    assert out[0]["pushed"] == "https://github.example/o/r/pull/8" and watchers


def test_manual_mode_asks_before_the_push_and_takes_no_telegram_approval(ctx, repo, gh, watchers, monkeypatch):
    import agent.execute.loop as loop

    root, _ = repo
    ctx.config.github.mode = "manual"
    t = gtask(ctx)

    def fake_run(ctx_, tid):
        _committed(ctx_, load_task(ctx_.conn, tid), root)
        ctx_.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        return loop.TaskResult(task_id=tid, status="done")

    monkeypatch.setattr(loop, "run_task", fake_run)
    out = runner.run_pending(ctx, gh.client)
    aid = out[0]["approval_id"]
    assert not any(c[:2] == ["pr", "create"] for c in gh()) and not watchers
    tx = FakeTransport()
    bot = TelegramBot(ctx, tx, ctx.config.channels.telegram)
    allow_sender(ctx.conn, "7")
    bot._bind(t.id, "7")
    r = bot.handle_update({"update_id": 1, "callback_query": {"id": "c", "from": {"id": 7}, "data": f"approve:{aid}",
                                                              "message": {"chat": {"id": 7}}}})
    assert r["action"] == "refused"
    assert ctx.conn.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0] == "pending"
    ctx.config.display_name = "carol"
    ctx.resolve_approval(aid, True)
    out = runner.run_pending(ctx, gh.client)
    assert out[0]["pushed"].startswith("https://") and watchers
    assert out[0]["who"]["push_approved_by"] == "carol"
    assert runner.run_pending(ctx, gh.client) == []


def test_manual_mode_gates_every_side_effecting_step_and_auto_does_not(ctx):
    t = gtask(ctx)
    spec = ctx.tools.get("write_file")
    args = {"path": "work/a.txt", "content": "x"}
    ctx.config.autonomy.approve_scoped_writes = True
    ctx.config.github.mode = "manual"
    d = gate_tool_call(ctx, t, spec, args)
    assert d.verdict == "needs_approval" and "github.mode" in d.reason
    push = ctx.tools.get("pr_push")
    assert gate_tool_call(ctx, t, push, {}).verdict == "needs_approval"
    ctx.config.github.mode = "auto"
    assert gate_tool_call(ctx, t, push, {}).allowed


def test_plan_mode_drafts_a_plan_and_waits(ctx, monkeypatch):
    import agent.execute.loop as loop
    import agent.plan.planner as planner

    ctx.config.github.mode = "plan"
    t = gtask(ctx)
    drafted = []
    monkeypatch.setattr(planner, "draft_plan", lambda c, task, *a, **k: drafted.append(task.id))
    monkeypatch.setattr(loop, "run_task", lambda *a, **k: pytest.fail("ran before the plan was approved"))
    out = runner.run_pending(ctx, client.Gh())
    assert drafted == [t.id] and out[0]["status"] == "plan_waiting"
    runner.run_pending(ctx, client.Gh())
    assert drafted == [t.id], "the plan is drafted once"


@pytest.mark.parametrize(("mode", "plan_first", "asks"), [("auto", False, False), ("manual", False, True),
                                                          ("plan", True, True)])
def test_one_policy_answers_every_mode_question(ctx, mode, plan_first, asks):
    from agent.github.policy import GithubPolicy

    ctx.config.github.mode = mode
    p = ctx.config.github.policy
    assert p == GithubPolicy(mode=mode) and p.merge == "when-green"
    assert (p.plan_first, p.ask_each_step, p.push_asks) == (plan_first, asks, asks)
