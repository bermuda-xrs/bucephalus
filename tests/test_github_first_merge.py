# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.github import checks, client, merge
from agent.github.client import Resp
from test_github_merge import (  # noqa: F401
    HEAD, URL, follow, gh, gtask, poll, told, with_checks,
)

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


class WatchGh:
    def __init__(self):
        self.runs = {"total_count": 0, "check_runs": []}
        self.status = {"state": "pending", "total_count": 0, "statuses": []}
        self.status_code = 200
        self.status_exc = None
        self.calls = []

    def api(self, path, headers=None):
        self.calls.append(path)
        if path.rstrip("/").endswith("/status"):
            if self.status_exc is not None:
                raise self.status_exc
            return Resp(self.status_code, {}, self.status if self.status_code == 200 else None)
        return Resp(200, {}, self.runs)


def test_an_app_token_tells_git_to_use_https_for_github_ssh():
    with_token, env = client.Gh(token=lambda: "ghs_x").git_net()
    without, none = client.Gh().git_net()
    assert env == {client.APP_TOKEN_ENV: "ghs_x"} and none is None
    assert "url.https://github.com/.insteadOf=git@github.com:" in with_token
    assert "url.https://github.com/.insteadOf=ssh://git@github.com/" in with_token
    assert all("insteadOf" not in a for a in without)


@needs_git
def test_git_sees_both_app_net_insteadof_rules(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    r = subprocess.run(["git", "-C", str(tmp_path), *client.APP_NET, "config", "--get-regexp", r"^url\..*\.insteadof$"],
                       capture_output=True, text=True, encoding="utf-8")
    assert "git@github.com:" in r.stdout and "ssh://git@github.com/" in r.stdout


def test_the_app_doc_asks_for_commit_statuses_read():
    text = Path(__file__).resolve().parents[1].joinpath("docs", "GITHUB_APP.md").read_text(encoding="utf-8")
    after = text.split("Commit statuses", 1)
    assert len(after) == 2 and "Read-only" in after[1][:40]


def test_a_draft_whose_github_status_is_blocked_is_merged(ctx, gh):
    t = gtask(ctx)
    gh.view = {**gh.view, "isDraft": True, "mergeStateStatus": "BLOCKED"}
    out = merge.after_checks(ctx, t.id, gh)
    assert out["merged"] == URL and ("pr", "ready", URL) in gh.calls
    assert gh.merged == [("pr", "merge", URL, "--squash", "--match-head-commit", HEAD)]


def _allow(gh, **fields):
    real = gh.run

    def run(*args, stdin=None):
        if args[:2] == ("repo", "view"):
            gh.calls.append(args)
            return subprocess.CompletedProcess(list(args), 0, json.dumps(fields), "")
        return real(*args, stdin=stdin)

    gh.run = run


def test_merge_uses_a_merge_commit_when_squash_is_not_allowed(ctx, gh):
    _allow(gh, squashMergeAllowed=False, mergeCommitAllowed=True, rebaseMergeAllowed=True)
    t = gtask(ctx)
    assert merge.after_checks(ctx, t.id, gh)["merged"] == URL
    assert gh.merged == [("pr", "merge", URL, "--merge", "--match-head-commit", HEAD)]


def test_merge_uses_rebase_when_only_rebase_is_allowed(ctx, gh):
    _allow(gh, squashMergeAllowed=False, mergeCommitAllowed=False, rebaseMergeAllowed=True)
    t = gtask(ctx)
    assert merge.after_checks(ctx, t.id, gh)["merged"] == URL
    assert gh.merged == [("pr", "merge", URL, "--rebase", "--match-head-commit", HEAD)]


def test_a_merge_queue_is_not_recorded_as_merged_and_is_looked_at_again(ctx, gh):
    real = gh.run

    def run(*args, stdin=None):
        out = real(*args, stdin=stdin)
        if args[:2] == ("pr", "merge") and out.returncode == 0:
            gh.view = {**gh.view, "state": "OPEN", "isDraft": False}
        return out

    gh.run = run
    t = gtask(ctx)
    with_checks(gh)
    follow(ctx, t, gh)
    assert gh.merged == [("pr", "merge", URL, "--squash", "--match-head-commit", HEAD)]
    assert not ctx.log.has(t.id, "pr.merged")
    assert any(merge.QUEUED in x for x in told(ctx))
    assert t.id in merge.open_steps(ctx)
    poll(ctx, gh)
    assert len(gh.merged) == 1 and t.id in merge.open_steps(ctx)
    gh.view = {**gh.view, "state": "MERGED"}
    poll(ctx, gh)
    assert ctx.log.has(t.id, "pr.merged") and t.id not in merge.open_steps(ctx)
    assert len(gh.merged) == 1


def test_a_merge_that_a_person_approved_is_also_followed_through_the_queue(ctx, gh):
    real = gh.run

    def run(*args, stdin=None):
        out = real(*args, stdin=stdin)
        if args[:2] == ("pr", "merge"):
            gh.view = {**gh.view, "state": "OPEN"}
        return out

    gh.run = run
    t = gtask(ctx)
    gh.view = {**gh.view, "isDraft": False, "mergeStateStatus": "BLOCKED"}
    assert "approval_id" in merge.after_checks(ctx, t.id, gh)
    assert t.id not in merge.open_steps(ctx)
    assert merge.merge(ctx, t.id, gh, URL, HEAD, "alice", auto=False) == {"queued": URL}
    assert t.id in merge.open_steps(ctx) and not ctx.log.has(t.id, "pr.merged")


@pytest.mark.parametrize("code", [200, 403, 404])
def test_a_watch_with_no_runs_and_no_statuses_ends_after_five_minutes(ctx, task, code):
    g, now = WatchGh(), [0]
    g.status_code = code

    def sleep(_s):
        now[0] += 300

    out = checks.watch(ctx, task.id, "b", g, sleep=sleep, clock=lambda: now[0])
    assert out["result"] == "passed" and out["failed"] == [] and out["checks"] == 0
    assert now[0] == 300
    assert any(p.rstrip("/").endswith("/status") for p in g.calls)


def test_commit_statuses_alone_end_the_watch(ctx, task):
    g = WatchGh()
    g.status = {"state": "success", "total_count": 1, "statuses": [{"state": "success", "context": "ci/travis"}]}
    out = checks.watch(ctx, task.id, "b", g, sleep=lambda s: pytest.fail("statuses have ended"))
    assert out["result"] == "passed" and out["failed"] == []


def test_a_failed_commit_status_is_reported_like_a_failed_run(ctx, task):
    g = WatchGh()
    g.status = {"state": "failure", "total_count": 1, "statuses": [{"state": "failure", "context": "ci/travis"}]}
    out = checks.watch(ctx, task.id, "b", g, sleep=lambda s: pytest.fail("failed statuses have ended"))
    assert out["result"] == "failed" and out["failed"] == ["ci/travis"]


def test_a_pending_status_keeps_the_watch_open_after_runs_complete(ctx, task):
    g, now = WatchGh(), [0]
    g.runs = {"total_count": 1, "check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]}
    g.status = {"state": "pending", "total_count": 1, "statuses": [{"state": "pending", "context": "deploy"}]}

    def sleep(_s):
        now[0] += 10 ** 6

    out = checks.watch(ctx, task.id, "b", g, sleep=sleep, clock=lambda: now[0])
    assert out["result"] == "timed out"


@pytest.mark.parametrize("bad", [500, OSError("no network")])
def test_a_failed_status_read_does_not_count_as_none(ctx, task, bad):
    g, now = WatchGh(), [0]
    g.runs = {"total_count": 1, "check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]}
    if isinstance(bad, int):
        g.status_code = bad
    else:
        g.status_exc = bad

    def sleep(_s):
        now[0] += 10 ** 6

    out = checks.watch(ctx, task.id, "b", g, sleep=sleep, clock=lambda: now[0])
    assert out["result"] == "timed out"
