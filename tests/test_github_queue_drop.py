# ruff: noqa: F811
from __future__ import annotations

import json
import subprocess

import pytest

from agent.github import checks, merge, runner
from test_github_merge import (  # noqa: F401
    HEAD, URL, asked, follow, gh, gtask, poll, with_checks,
)


@pytest.fixture(autouse=True)
def no_grace(monkeypatch):
    monkeypatch.setattr(merge, "QUEUE_S", 0)


def stay_open(gh):
    real = gh.run

    def run(*args, stdin=None):
        out = real(*args, stdin=stdin)
        if args[:2] == ("pr", "merge") and out.returncode == 0:
            gh.view = {**gh.view, "state": "OPEN", "isDraft": False}
        return out

    gh.run = run


def graphql(gh, *, in_queue=True, auto=None, raw=None, rc=0, boom=None):
    real = gh.run

    def run(*args, stdin=None):
        if args[:2] == ("api", "graphql"):
            gh.calls.append(args)
            if boom is not None:
                raise boom
            body = raw if isinstance(raw, str) else json.dumps(
                raw if raw is not None else {"data": {"resource": {
                    "isInMergeQueue": in_queue, "autoMergeRequest": auto}}})
            return subprocess.CompletedProcess(list(args), rc, body, "graphql failed" if rc else "")
        return real(*args, stdin=stdin)

    gh.run = run


def queued_pr(ctx, gh):
    stay_open(gh)
    t = gtask(ctx)
    with_checks(gh)
    follow(ctx, t, gh)
    assert t.id in merge.open_steps(ctx) and not ctx.log.has(t.id, "pr.merged")
    return t


def test_github_dropping_the_merge_queue_asks_once_and_does_not_merge_again(ctx, gh):
    t = queued_pr(ctx, gh)
    graphql(gh, in_queue=False)
    poll(ctx, gh)
    rows = asked(ctx, t.id)
    assert len(gh.merged) == 1 and rows
    assert json.loads(rows[0][2]) == {"url": URL, "head": HEAD}
    reason = ctx.conn.execute("SELECT reason FROM approvals WHERE task_id=?", (t.id,)).fetchone()[0]
    assert "GitHub's merge queue dropped it" in reason
    assert t.id not in merge.open_steps(ctx)
    poll(ctx, gh)
    assert len(asked(ctx, t.id)) == 1 and len(gh.merged) == 1
    assert "merged" not in merge.after_checks(ctx, t.id, gh) and len(gh.merged) == 1
    aid = ctx.conn.execute("SELECT id FROM approvals WHERE task_id=? AND status='pending'", (t.id,)).fetchone()[0]
    ctx.resolve_approval(aid, False)
    assert runner.run_pending(ctx, gh)[-1]["status"] == "denied" and len(gh.merged) == 1


@pytest.mark.parametrize("kwargs", [
    {"in_queue": True},
    {"in_queue": False, "auto": {"enabledAt": "2024-01-01T00:00:00Z"}},
    {"raw": {"errors": [{"message": "timeout"}]}},
    {"raw": {"data": {"resource": None}}},
    {"raw": {"data": {"resource": {"isInMergeQueue": False}}}},
    {"raw": {"data": {"resource": {"isInMergeQueue": "false", "autoMergeRequest": None}}}},
    {"raw": ""},
    {"rc": 1, "raw": {"message": "Bad credentials"}},
    {"boom": subprocess.TimeoutExpired("gh", 120)},
])
def test_a_queued_step_stays_queued_until_github_clearly_says_it_dropped(ctx, gh, kwargs):
    t = queued_pr(ctx, gh)
    graphql(gh, **kwargs)
    poll(ctx, gh)
    assert asked(ctx, t.id) == [] and t.id in merge.open_steps(ctx) and len(gh.merged) == 1
    graphql(gh, in_queue=False)
    poll(ctx, gh)
    assert asked(ctx, t.id) and "GitHub's merge queue dropped it" in ctx.conn.execute(
        "SELECT reason FROM approvals WHERE task_id=?", (t.id,)).fetchone()[0]
    assert len(gh.merged) == 1


def test_a_pull_request_that_was_queued_a_moment_ago_is_not_taken_for_dropped(ctx, gh, monkeypatch):
    monkeypatch.setattr(merge, "QUEUE_S", 300)
    t = queued_pr(ctx, gh)
    graphql(gh, in_queue=False)
    poll(ctx, gh)
    assert asked(ctx, t.id) == [] and t.id in merge.open_steps(ctx)


def test_only_the_commit_that_was_pushed_is_offered_after_a_drop(ctx, gh):
    t = queued_pr(ctx, gh)
    graphql(gh, in_queue=False)
    gh.view = {**gh.view, "headRefOid": "f" * 40}
    poll(ctx, gh)
    assert json.loads(asked(ctx, t.id)[0][2])["head"] == HEAD
    assert "merge_refused" in merge.merge(ctx, t.id, gh, URL, HEAD, "alice", auto=False) and len(gh.merged) == 1


def test_a_look_at_a_queued_step_asks_github_at_most_twice(ctx, gh):
    t = queued_pr(ctx, gh)
    graphql(gh, in_queue=True)
    n = len(gh.calls)
    assert checks.look(ctx, gh) == [{"task_id": t.id, "merge": "queued"}]
    added = gh.calls[n:]
    assert 1 <= len(added) <= 2
    blob = " ".join(str(a) for c in added if c[:2] == ("api", "graphql") for a in c)
    assert "isInMergeQueue" in blob and "autoMergeRequest" in blob and "resource(url:" in blob.replace(" ", "")
    assert URL in blob
