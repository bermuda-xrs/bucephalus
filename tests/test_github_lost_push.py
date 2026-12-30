# ruff: noqa: F811
from __future__ import annotations

import shutil

import pytest

import agent.execute.loop as loop
from agent.github import intake, repair, runner
from agent.kernel.tasks import load_task
from agent.runlock import task_lock
from test_github_intake import gh_ctx  # noqa: F401
from test_github_repair import PASS, Ran, fake_fix, judge_says, opened, review, types  # noqa: F401
from test_github_safety import gh, trouble  # noqa: F401
from test_pr_open import _committed, _git, repo  # noqa: F401
from test_pr_push import gtask, watchers  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
URL = "https://github.example/o/r/pull/8"


def ends(ctx, tid, root):
    _committed(ctx, load_task(ctx.conn, tid), root)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    return loop.TaskResult(task_id=tid, status="done")


def head_of(root, tid):
    return _git(root, "rev-parse", f"refs/heads/bucephalus/{tid}")


def pushed(out):
    return [e["task_id"] for e in out if e.get("pushed")]


def test_a_lost_push_is_taken_up_and_a_task_from_before_this_change_is_not(ctx, repo, gh, watchers):
    root, _ = repo
    old, new = gtask(ctx), gtask(ctx)
    for t in (old, new):
        _committed(ctx, t, root)
        ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    ctx.log.append(new.id, "github.ready", {"head": head_of(root, new.id)})
    out = runner.run_pending(ctx, gh.client)
    assert new.id in pushed(out) and old.id not in pushed(out)
    assert ctx.log.has(new.id, "pr.opened") and not ctx.log.has(old.id, "pr.opened")
    assert runner.run_pending(ctx, gh.client) == []


def test_a_crash_between_done_and_push_is_pushed_on_the_next_look(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    t = gtask(ctx)
    monkeypatch.setattr(loop, "run_task", lambda c, tid, **k: ends(c, tid, root))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh.client)
    assert ctx.log.has(t.id, "github.ready") and not ctx.log.has(t.id, "pr.opened")
    monkeypatch.setattr(runner, "_deliver", real)
    out = runner.run_pending(ctx, gh.client)
    assert out[0]["pushed"] == URL and ctx.log.has(t.id, "pr.opened")
    assert runner.run_pending(ctx, gh.client) == []


def test_a_lost_push_in_manual_mode_asks_with_the_same_settings(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    ctx.config.github.mode = "manual"
    gtask(ctx)
    monkeypatch.setattr(loop, "run_task", lambda c, tid, **k: ends(c, tid, root))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh.client)
    monkeypatch.setattr(runner, "_deliver", real)
    out = runner.run_pending(ctx, gh.client)
    assert out[0]["approval_id"] and not gh("pr", "create")
    ctx.resolve_approval(out[0]["approval_id"], True)
    assert runner.run_pending(ctx, gh.client)[0]["pushed"] == URL


def test_a_repair_round_stopped_before_the_push_is_pushed_later(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert ctx.log.has(tid, "github.ready") and ctx.log.has(tid, "github.repaired")
    monkeypatch.setattr(runner, "_deliver", real)
    out = runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert out[0]["pushed"] == URL
    assert types(ctx, tid).count("pr.pushed") == 1


def test_a_repair_round_stopped_before_it_finished_is_finished_later(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    real = repair.finish_round
    monkeypatch.setattr(repair, "finish_round", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert repair.round_open(ctx.log, tid) and ctx.log.has(tid, "github.ready")
    monkeypatch.setattr(repair, "finish_round", real)
    out = runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert out[0]["pushed"] == URL and not repair.round_open(ctx.log, tid)


def test_a_later_round_lost_push_is_taken_up_after_an_earlier_push(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    fake_fix(monkeypatch, text="second fix\n")
    intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "again"))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    monkeypatch.setattr(runner, "_deliver", real)
    out = runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert out[0]["pushed"] == URL
    assert types(ctx, tid).count("pr.pushed") == 2


def test_a_comment_is_kept_while_a_lost_push_is_open(opened, monkeypatch):
    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    monkeypatch.setattr(runner, "_deliver", real)
    out = intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "again"))
    assert out["action"] == "kept" and types(ctx, tid).count("github.repair") == 1


def test_a_lost_push_is_left_alone_while_another_program_holds_the_task(ctx, repo, gh, watchers):
    root, _ = repo
    t = gtask(ctx)
    _committed(ctx, t, root)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    ctx.log.append(t.id, "github.ready", {"head": head_of(root, t.id)})
    with task_lock(ctx, t.id):
        assert runner.run_pending(ctx, gh.client) == [] and not ctx.log.has(t.id, "pr.opened")
    assert runner.run_pending(ctx, gh.client)[0]["pushed"] == URL


def test_a_refused_lost_push_is_not_tried_again(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    t = gtask(ctx)
    _committed(ctx, t, root)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    ctx.log.append(t.id, "github.ready", {"head": head_of(root, t.id)})
    n = {"n": 0}

    def once(*a, **k):
        n["n"] += 1
        raise runner.GitModeError("the diff touches ci.yml")

    monkeypatch.setattr(runner, "pr_push", once)
    out = runner.run_pending(ctx, gh.client)
    assert "ci.yml" in out[0]["push_refused"] and n["n"] == 1
    assert runner.run_pending(ctx, gh.client) == [] and n["n"] == 1
    assert "ci.yml" in trouble(ctx)[0]


@pytest.mark.parametrize("how", ["branch", "worktree"])
def test_a_lost_push_whose_worktree_or_branch_is_gone_is_left_alone(ctx, repo, gh, watchers, tmp_path, how):
    root, _ = repo
    live, gone = gtask(ctx), gtask(ctx)
    for t in (live, gone):
        _committed(ctx, t, root)
        ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
        ctx.log.append(t.id, "github.ready", {"head": head_of(root, t.id)})
    if how == "branch":
        _git(root, "branch", "-D", f"bucephalus/{gone.id}")
    else:
        missing = tmp_path / "gone-worktree"
        ctx.log.append(gone.id, "git.worktree", {"path": str(missing), "scopes": ["work"], "identity": ""})
    assert live.id in pushed(runner.run_pending(ctx, gh.client))
    assert not ctx.log.has(gone.id, "pr.opened")


def test_a_denied_push_is_not_taken_up_again(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    ctx.config.github.mode = "manual"
    t = gtask(ctx)
    monkeypatch.setattr(loop, "run_task", lambda c, tid, **k: ends(c, tid, root))
    real = runner._deliver
    monkeypatch.setattr(runner, "_deliver", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh.client)
    monkeypatch.setattr(runner, "_deliver", real)
    aid = runner.run_pending(ctx, gh.client)[0]["approval_id"]
    ctx.resolve_approval(aid, False)
    assert runner.run_pending(ctx, gh.client)[0]["status"] == "denied"
    assert runner.run_pending(ctx, gh.client) == [] and not ctx.log.has(t.id, "pr.opened")


def test_a_task_that_cannot_be_read_does_not_hold_the_others(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    bad, good = gtask(ctx), gtask(ctx)
    for t in (bad, good):
        _committed(ctx, t, root)
        ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
        ctx.log.append(t.id, "github.ready", {"head": head_of(root, t.id)})
    real = runner._unfinished_push
    monkeypatch.setattr(runner, "_unfinished_push", lambda c, tid: real(c, tid) if tid != bad.id else {}["x"])
    assert pushed(runner.run_pending(ctx, gh.client)) == [good.id]


def test_a_repair_whose_commit_fails_says_so(opened, monkeypatch):
    from agent import gitmode

    ctx, tid, gh = opened
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    monkeypatch.setattr(gitmode, "commit_scope", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    out = runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert "the commit failed" in out[0]["repair"]
    kept = ctx.log.last(tid, "git.skipped")["payload"]["why"]
    assert "disk full" in kept and "disk full" not in ctx.log.last(tid, "github.repaired")["payload"]["result"]


def test_poll_takes_up_a_lost_push(ctx, repo, gh, watchers, monkeypatch):
    root, _ = repo
    t = gtask(ctx)
    _committed(ctx, t, root)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    ctx.log.append(t.id, "github.ready", {"head": head_of(root, t.id)})
    p = runner.Poller(ctx, gh.client)
    monkeypatch.setattr(p, "poll", lambda: 0.0)
    monkeypatch.setattr(p, "_isolated", None)
    monkeypatch.setattr(repair, "isolator", lambda ctx: None)
    p.step()
    assert ctx.log.has(t.id, "pr.opened")
