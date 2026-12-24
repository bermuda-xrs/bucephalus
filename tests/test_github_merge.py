from __future__ import annotations

import json
import subprocess

import pytest

from agent.github import checks, intake, merge, runner
from agent.github.client import Resp
from agent.github.policy import GithubPolicy
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract
from agent.security.origin import GITHUB

URL = "https://github.example/o/r/pull/8"
HEAD = "a" * 40


class FakeGh:
    def __init__(self):
        self.calls: list[tuple] = []
        self.required = [{"name": "ci", "bucket": "pass"}]
        self.all = [{"name": "ci", "bucket": "pass"}]
        self.view = {"headRefOid": HEAD, "isDraft": True, "mergeStateStatus": "DRAFT", "changedFiles": 1,
                     "isCrossRepository": False}
        self.files = [{"filename": "work/a.txt", "status": "added"}]
        self.after_ready = "CLEAN"
        self.perm = "write"
        self.merge_rc = 0

    def at(self, cwd):
        return self

    def run(self, *args, stdin=None):
        self.calls.append(args)
        out, rc = "", 0
        if args[:2] == ("pr", "checks"):
            out, rc = json.dumps(self.required if "--required" in args else self.all), 0
        elif args[:2] == ("pr", "view"):
            out = json.dumps(self.view) if self.view else ""
        elif args[:2] == ("pr", "ready"):
            self.view = {**self.view, "isDraft": False, "mergeStateStatus": self.after_ready}
        elif args[:2] == ("pr", "merge"):
            rc = self.merge_rc
        return subprocess.CompletedProcess(list(args), rc, out, "refused by github" if rc else "")

    def api(self, path, headers=None):
        self.calls.append(("api", path))
        if "/pulls/" in path:
            return Resp(200, {}, self.files)
        return Resp(200, {}, {"permission": self.perm})

    @property
    def merged(self):
        return [c for c in self.calls if c[:2] == ("pr", "merge")]


@pytest.fixture
def gh():
    g = FakeGh()
    yield g
    assert not any("--admin" in c for c in g.calls), "an admin bypass is never used"


def gtask(ctx, actor="alice", judge="verify.passed"):
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="fix issue 5", artifact_scope=["work"]),
                    Budget(usd=1.0, seconds=600), origin=GITHUB)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    ctx.conn.commit()
    ctx.log.append(t.id, "github.event", {"actor": actor, "kind": "assigned", "repo": "o/r"})
    ctx.log.append(t.id, "pr.opened", {"url": URL, "branch": f"bucephalus/{t.id}", "head": HEAD})
    if judge:
        ctx.log.append(t.id, judge, {"verifier": "judge", "score": 1.0})
    intake.allow(ctx.conn, "alice", "merge")
    return t


def asked(ctx, tid):
    return ctx.conn.execute("SELECT tool, asker, args_json FROM approvals WHERE task_id=? AND status='pending'",
                            (tid,)).fetchall()


def test_the_default_is_when_green_and_the_policy_carries_it(ctx):
    assert GithubPolicy().merge == "when-green"
    assert ctx.config.github.policy.merge == "when-green"
    ctx.config.github.merge = "never"
    assert ctx.config.github.policy == GithubPolicy(mode=ctx.config.github.mode, merge="never")


def test_when_green_merges_when_every_condition_holds(ctx, gh):
    t = gtask(ctx)
    out = merge.after_checks(ctx, t.id, gh)
    assert out["merged"] == URL
    assert gh.merged == [("pr", "merge", URL, "--squash", "--match-head-commit", HEAD)]
    assert ("pr", "ready", URL) in gh.calls
    assert ("api", "repos/o/r/collaborators/alice/permission") in gh.calls
    assert asked(ctx, t.id) == []
    ev = ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='pr.merged'", (t.id,)).fetchone()
    assert json.loads(ev[0])["head"] == HEAD


def _failing_check(ctx, gh):
    gh.required = [{"name": "ci", "bucket": "pass"}, {"name": "lint", "bucket": "fail"}]


def _pending_check(ctx, gh):
    gh.required = [{"name": "ci", "bucket": "pending"}]


def _no_checks(ctx, gh):
    gh.required, gh.all = [], []


def _judge_failed(ctx, gh):
    return gtask(ctx, judge="verify.failed")


def _judge_never_ran(ctx, gh):
    return gtask(ctx, judge=None)


def _protection_blocks(ctx, gh):
    gh.view = {**gh.view, "isDraft": False, "mergeStateStatus": "BLOCKED"}


def _protection_blocks_once_ready(ctx, gh):
    gh.after_ready = "BLOCKED"


def _not_in_merge_list(ctx, gh):
    return gtask(ctx, actor="bob")


def _no_write_access(ctx, gh):
    gh.perm = "read"


def _workflow_diff(ctx, gh):
    gh.view = {**gh.view, "changedFiles": 2}
    gh.files = [{"filename": "work/a.txt"}, {"filename": ".github/workflows/ci.yml"}]


def _other_github_file(ctx, gh):
    gh.view = {**gh.view, "changedFiles": 2}
    gh.files = [{"filename": "work/a.txt"}, {"filename": ".github/CODEOWNERS"}]


def _someone_else_pushed(ctx, gh):
    gh.view = {**gh.view, "headRefOid": "c" * 40}


def _files_not_all_listed(ctx, gh):
    gh.view = {**gh.view, "changedFiles": 101}


def _github_refuses(ctx, gh):
    gh.merge_rc = 1


@pytest.mark.parametrize("block", [_failing_check, _pending_check, _no_checks, _judge_failed, _judge_never_ran,
                                   _protection_blocks, _protection_blocks_once_ready, _not_in_merge_list,
                                   _no_write_access, _workflow_diff, _other_github_file, _someone_else_pushed,
                                   _files_not_all_listed, _github_refuses])
def test_each_condition_blocks_when_green_on_its_own_and_falls_back_to_ask(ctx, gh, block):
    t = block(ctx, gh) or gtask(ctx)
    out = merge.after_checks(ctx, t.id, gh)
    assert "merged" not in out and out["approval_id"]
    if block is not _github_refuses:
        assert gh.merged == []
    rows = asked(ctx, t.id)
    assert [(r[0], r[1]) for r in rows] == [("pr_merge", "harness")]
    assert json.loads(rows[0][2]) == {"url": URL, "head": gh.view["headRefOid"]}


def test_a_human_not_in_merge_gets_ask_even_with_write_access(ctx, gh):
    t = gtask(ctx, actor="bob")
    intake.allow(ctx.conn, "bob", "trigger")
    out = merge.after_checks(ctx, t.id, gh)
    assert gh.merged == [] and out["approval_id"]
    assert any("merge" in b for b in out["blocks"])


def test_never_never_merges_nor_asks(ctx, gh):
    ctx.config.github.merge = "never"
    t = gtask(ctx)
    assert merge.after_checks(ctx, t.id, gh) == {"merge": "never"}
    assert gh.calls == [] and asked(ctx, t.id) == []


def test_ask_asks_even_when_green_and_merges_only_after_approval(ctx, gh):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    out = merge.after_checks(ctx, t.id, gh)
    assert gh.merged == [] and out["approval_id"]
    runner.run_pending(ctx, gh)
    assert gh.merged == [], "a pending ask merges nothing"
    ctx.resolve_approval(out["approval_id"], True, by="carol")
    res = runner.run_pending(ctx, gh)
    assert gh.merged == [("pr", "merge", URL, "--squash", "--match-head-commit", HEAD)]
    assert res[-1]["merged"] == URL
    ev = ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='pr.merged'", (t.id,)).fetchone()
    assert json.loads(ev[0])["by"] == "carol"
    runner.run_pending(ctx, gh)
    assert len(gh.merged) == 1, "an answer is used once"


def test_a_denied_ask_merges_nothing(ctx, gh):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    out = merge.after_checks(ctx, t.id, gh)
    ctx.resolve_approval(out["approval_id"], False)
    assert runner.run_pending(ctx, gh)[-1] == {"task_id": t.id, "status": "denied"}
    assert gh.merged == []


def test_an_approved_merge_refuses_a_head_that_moved(ctx, gh):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    out = merge.after_checks(ctx, t.id, gh)
    ctx.resolve_approval(out["approval_id"], True)
    gh.view = {**gh.view, "headRefOid": "b" * 40}
    res = runner.run_pending(ctx, gh)
    assert gh.merged == [] and "moved" in res[-1]["merge_refused"]


def test_a_new_ask_replaces_the_old_one(ctx, gh):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    merge.after_checks(ctx, t.id, gh)
    merge.after_checks(ctx, t.id, gh)
    assert len(asked(ctx, t.id)) == 1


def test_the_checks_watcher_hands_its_result_to_the_merge_step(ctx, gh, monkeypatch):
    t = gtask(ctx)
    seen = []
    monkeypatch.setattr(merge, "after_checks", lambda ctx, tid, client: seen.append(tid) or {})
    gh.api = lambda path, headers=None: Resp(200, {}, {"check_runs": [{"name": "ci", "status": "completed",
                                                                         "conclusion": "success"}]})
    checks.start_watcher(ctx, t.id, f"bucephalus/{t.id}", gh, sleep=lambda s: None).join(5)
    assert seen == [t.id]
