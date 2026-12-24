# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import threading
import time

import pytest

from agent.execute.isolate import IsolationUnavailable
from agent.github import intake, repair, runner
from test_github_repair import (PASS, Ran, fake_fix, gh_ctx, git, judge_says, open_task,  # noqa: F401
                                review, types, worktree)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


class Stop(Exception):
    pass


@pytest.fixture
def round_one(gh_ctx, monkeypatch):
    ctx, tid, gh = open_task(gh_ctx, monkeypatch)
    judge_says(ctx, PASS)
    fake_fix(monkeypatch)
    intake.handle(ctx, gh, "pull_request_review_comment", "r1", review(tid))
    return ctx, tid, gh


def _poller(ctx, gh, monkeypatch, on_poll):
    poller, polls = runner.Poller(ctx, gh), []

    def once():
        polls.append(threading.current_thread() is threading.main_thread())
        on_poll(len(polls))
        return 0.01

    monkeypatch.setattr(poller, "once", once)
    return poller, polls


def _stop(_s):
    raise Stop


def test_polling_goes_on_while_isolation_starts(round_one, monkeypatch):
    ctx, tid, gh = round_one
    polled = threading.Event()

    def slow(where, argv, *, timeout_s):
        assert polled.wait(20), "nothing was polled while the isolation was starting"
        return Ran(0, "ok")

    monkeypatch.setattr(repair, "isolator", lambda ctx: slow)
    poller, polls = _poller(ctx, gh, monkeypatch, lambda n: n >= 3 and polled.set())
    with pytest.raises(Stop):
        poller.run(sleep=_stop)
    assert len(polls) >= 3 and all(polls), "the database is used from one thread only"
    assert "git.committed" in types(ctx, tid)[types(ctx, tid).index("github.repair"):]


def test_a_comment_that_comes_during_the_checks_is_worked_on_not_lost(round_one, monkeypatch):
    ctx, tid, gh = round_one
    tip = git("rev-parse", f"refs/heads/bucephalus/{tid}", where=ctx.config.root)
    came = threading.Event()

    def slow(where, argv, *, timeout_s):
        assert came.wait(20)
        return Ran(0, "ok")

    def comment(n):
        if n == 1:
            assert intake.handle(ctx, gh, "pull_request_review_comment", "r2", review(tid, "and z"))["round"] == 2
            came.set()

    monkeypatch.setattr(repair, "isolator", lambda ctx: slow)
    poller, _ = _poller(ctx, gh, monkeypatch, comment)
    with pytest.raises(Stop):
        poller.run(sleep=_stop)
    assert git("rev-parse", f"refs/heads/bucephalus/{tid}", where=ctx.config.root) == tip, "round 1 was committed under round 2"
    assert repair.round_open(ctx.log, tid) and (worktree(ctx, tid) / "work" / intake.INBOX / "r2.json").is_file()
    out = runner.run_pending(ctx, gh, run_isolated=lambda w, a, *, timeout_s: Ran(0, "ok"))
    assert out[0]["round"] == 2 and out[0]["committed"] != tip


def test_a_start_that_fails_is_not_run_never_failed_checks(round_one, monkeypatch):
    ctx, tid, gh = round_one

    def broken(where, argv, *, timeout_s):
        raise IsolationUnavailable("the isolated run could not start (exit 1): tar: broken")

    monkeypatch.setattr(repair, "isolator", lambda ctx: broken)
    poller, _ = _poller(ctx, gh, monkeypatch, lambda n: None)
    with pytest.raises(Stop):
        poller.run(sleep=_stop)
    done = json.loads(ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='github.repaired'",
                                       (tid,)).fetchone()[0])
    assert done["checks"].startswith("not run") and "could not start" in done["checks"]
    assert done["result"] == "committed"


def test_a_wait_the_server_asked_for_is_kept_after_the_checks(gh_ctx, monkeypatch):
    poller = runner.Poller(gh_ctx, None)
    asked = []
    monkeypatch.setattr(poller, "once", lambda: asked.append(1) or 3600.0)
    t0 = time.monotonic()
    assert poller.poll() == 3600.0 and 3590 < poller.poll() <= 3600.0 and len(asked) == 1
    assert time.monotonic() - t0 < 5
