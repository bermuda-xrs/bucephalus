from __future__ import annotations

import getpass
import json
import shutil
import subprocess

import pytest

from agent.execute.loop.outcome import _git_commit
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract
from agent.who import local_user, trailers, who


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_the_local_user_is_the_os_user_or_the_configured_name(ctx):
    assert local_user(ctx.config) == getpass.getuser().replace("@", "")
    ctx.config.display_name = "Alice @ home"
    assert local_user(ctx.config) == "Alice  home"


def test_an_approval_records_the_approving_human(ctx, task):
    ctx.config.display_name = "alice"
    tool = ctx.tools.get("git_push")
    aid = ctx.request_approval(task, tool, {}, "push", 0)
    ctx.resolve_approval(aid, approve=True)
    ev = json.loads(ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='human.approved'",
                                     (task.id,)).fetchone()[0])
    assert ev["by"] == "alice"
    aid = ctx.request_approval(task, tool, {}, "push", 1)
    ctx.resolve_approval(aid, approve=True, by="telegram 42")
    assert who(ctx, task)["approved_by"] == ["alice", "telegram 42"]


@pytest.mark.parametrize("origin,requester", [("local", "alice"), ("bench", "alice"), ("telegram", "telegram"),
                                              ("webhook", "webhook"), ("schedule", "schedule")])
def test_the_requester_follows_the_origin(ctx, origin, requester):
    ctx.config.display_name = "alice"
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g"), Budget(usd=1, seconds=60), origin=origin)
    w = who(ctx, t)
    assert w["requested_by"] == requester and w["agent"] == "Bucephalus" and w["github_actor"] is None


def test_trailers_name_requester_approver_and_agent(ctx, task):
    ctx.config.display_name = "alice"
    lines = trailers({**who(ctx, task), "approved_by": ["bob"], "backend": "cloud", "model": "m1"})
    assert lines == ["Requested-by: alice", "Approved-by: bob", "Agent: Bucephalus (cloud, m1)"]
    assert "Approved-by: none" in trailers(who(ctx, task))


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
@pytest.mark.parametrize("origin,requester", [("local", "alice"), ("telegram", "telegram")])
def test_commits_carry_the_trailers_for_each_origin(ctx, workspace, origin, requester):
    root = workspace.parent
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (workspace / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "work/base.txt")
    _git(root, "commit", "-q", "-m", "base")
    ctx.config.git_mode = True
    ctx.config.display_name = "alice"
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1, seconds=60),
                    origin=origin)
    (workspace / "a.txt").write_text("x\n", encoding="utf-8")
    _git_commit(ctx, t)
    msg = _git(root, "log", "-1", "--format=%B", f"bucephalus/{t.id}")
    assert f"Requested-by: {requester}" in msg and "Approved-by: none" in msg and "Agent: Bucephalus" in msg
    got = _git(root, "log", "-1", "--format=%(trailers:key=Requested-by,valueonly)", f"bucephalus/{t.id}")
    assert got.strip() == requester
    ev = json.loads(ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='git.committed'",
                                     (t.id,)).fetchone()[0])
    assert ev["who"]["requested_by"] == requester
