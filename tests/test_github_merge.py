from __future__ import annotations

import json
import subprocess
import threading
import time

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

    def named(self, repo):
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


GREEN = Resp(200, {}, {"total_count": 1, "check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]})


def with_checks(g, answer=GREEN):
    api = g.api
    g.api = lambda path, headers=None: answer if "check-runs" in path else api(path, headers)


def fails(g, what, times):
    left, real = [times], g.run

    def run(*args, stdin=None):
        if args[:2] == ("pr", what) and left[0]:
            left[0] -= 1
            raise subprocess.TimeoutExpired("gh", 120)
        return real(*args, stdin=stdin)
    g.run = run


def told(ctx):
    return [json.loads(r[0]).get("text", "") for r in ctx.conn.execute("SELECT detail_json FROM notifications ORDER BY created_at, rowid")]


def follow(ctx, t, g):
    checks.start_watcher(ctx, t.id, f"bucephalus/{t.id}", g, sleep=lambda s: None).join(30)


def poll(ctx, g):
    before = set(threading.enumerate())
    runner.Poller(ctx, g).step()
    for th in set(threading.enumerate()) - before:
        th.join(30)


@pytest.mark.parametrize("what", ["view", "ready", "merge"])
def test_a_timeout_in_the_merge_step_is_told_and_tried_again(ctx, gh, what):
    t = gtask(ctx)
    with_checks(gh)
    fails(gh, what, 1)
    follow(ctx, t, gh)
    assert len(gh.merged) == 1 and asked(ctx, t.id) == []
    assert len([x for x in told(ctx) if "merge step" in x and "retry 1 of" in x]) == 1


def test_a_merge_step_that_keeps_failing_becomes_a_question_after_the_retries(ctx, gh):
    t = gtask(ctx)
    with_checks(gh)
    fails(gh, "view", 99)
    follow(ctx, t, gh)
    assert gh.merged == []
    [row] = asked(ctx, t.id)
    assert json.loads(row[2]) == {"url": URL, "head": HEAD}
    assert len([x for x in told(ctx) if "merge step" in x]) == ctx.config.limits.max_retries + 1
    poll(ctx, gh)
    assert len(asked(ctx, t.id)) == 1


def test_a_merge_that_timed_out_but_happened_is_not_made_again(ctx, gh):
    t = gtask(ctx)
    with_checks(gh)
    real = gh.run

    def run(*args, stdin=None):
        out = real(*args, stdin=stdin)
        if args[:2] == ("pr", "merge"):
            gh.view = {**gh.view, "state": "MERGED"}
            raise subprocess.TimeoutExpired("gh", 120)
        return out

    gh.run = run
    follow(ctx, t, gh)
    assert len(gh.merged) == 1 and asked(ctx, t.id) == [] and ctx.log.has(t.id, "pr.merged")


def test_a_merge_step_lost_in_a_restart_is_taken_up_by_the_poller_once_and_told(ctx, gh):
    t = gtask(ctx)
    with_checks(gh)
    poll(ctx, gh)
    assert len(gh.merged) == 1 and [x for x in told(ctx) if "taken up again" in x]
    poll(ctx, gh)
    assert len(gh.merged) == 1 and len([x for x in told(ctx) if "taken up again" in x]) == 1
    assert ctx.log.count(t.id, "github.checks") == 1


def test_a_merge_step_that_was_lost_days_ago_asks_a_person(ctx, gh, monkeypatch):
    t = gtask(ctx)
    with_checks(gh)
    later = time.time() + 3 * 86400
    monkeypatch.setattr(merge.time, "time", lambda: later)
    poll(ctx, gh)
    poll(ctx, gh)
    assert gh.merged == []
    (reason, status), = ctx.conn.execute("SELECT reason, status FROM approvals WHERE task_id=?", (t.id,)).fetchall()
    assert status == "pending" and "pushed 3 days ago" in reason


@pytest.mark.parametrize("answer", [None, True, False])
def test_a_person_who_was_asked_is_not_asked_again_after_a_restart(ctx, gh, answer):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    with_checks(gh)
    follow(ctx, t, gh)
    aid = ctx.conn.execute("SELECT id FROM approvals WHERE task_id=?", (t.id,)).fetchone()[0]
    if answer is not None:
        ctx.resolve_approval(aid, answer)
    poll(ctx, gh)
    poll(ctx, gh)
    assert ctx.conn.execute("SELECT COUNT(*) FROM approvals WHERE task_id=?", (t.id,)).fetchone()[0] == 1
    assert len(gh.merged) == (1 if answer else 0)


def test_a_push_that_is_watched_by_one_program_is_not_watched_by_a_second(ctx, gh):
    t = gtask(ctx)
    inside, go = threading.Event(), threading.Event()
    with_checks(gh, Resp(200, {}, {"check_runs": []}))

    def sleep(s):
        inside.set()
        go.wait(20)
        with_checks(gh)

    first = checks.start_watcher(ctx, t.id, f"bucephalus/{t.id}", gh, sleep=sleep)
    assert inside.wait(20)
    try:
        follow(ctx, t, gh)
        assert checks.look(ctx, gh)[0]["checks"] == "still running"
        assert gh.merged == []
    finally:
        go.set()
        first.join(30)
    assert len(gh.merged) == 1 and ctx.log.count(t.id, "github.checks") == 1


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_pull_request_that_a_person_ended_is_left_alone(ctx, gh, state):
    t = gtask(ctx)
    gh.view = {**gh.view, "state": state}
    poll(ctx, gh)
    poll(ctx, gh)
    assert gh.merged == [] and asked(ctx, t.id) == [] and told(ctx) == []
    assert len([c for c in gh.calls if c[:2] == ("pr", "view")]) == 1


@pytest.mark.parametrize("state, said", [("MERGED", {"merged": URL}), ("CLOSED", {"merge_refused": merge.CLOSED})])
def test_an_approved_merge_of_a_pull_request_that_a_person_ended_meanwhile_is_not_made(ctx, gh, state, said):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    ctx.resolve_approval(merge.after_checks(ctx, t.id, gh)["approval_id"], True)
    gh.view["state"] = state
    entry = runner.run_pending(ctx, gh)[-1]
    assert said.items() <= entry.items()
    assert gh.merged == [] and ("pr", "ready", URL) not in gh.calls


def test_a_push_made_while_merging_was_off_is_not_merged_after_the_setting_changed(ctx, gh):
    ctx.config.github.merge = "never"
    gtask(ctx)
    poll(ctx, gh)
    ctx.config.github.merge = "when-green"
    with_checks(gh)
    poll(ctx, gh)
    assert gh.merged == [] and gh.calls == []


def test_github_run_decides_the_merge_when_the_checks_have_ended(ctx, gh):
    t = gtask(ctx)
    with_checks(gh, Resp(200, {}, {"check_runs": [{"name": "ci", "status": "in_progress"}]}))
    [r] = checks.look(ctx, gh)
    assert r["checks"] == "still running" and "github poll" in r["next"] and gh.merged == []
    with_checks(gh)
    assert checks.look(ctx, gh) == [{"task_id": t.id, "merged": URL}] and checks.look(ctx, gh) == []


def with_base(ctx, base="main"):
    t = gtask(ctx)
    ctx.log.append(t.id, "pr.opened", {"url": URL, "branch": f"bucephalus/{t.id}", "base": base, "head": HEAD})
    return t


def test_a_pull_request_on_its_own_target_branch_is_merged(ctx, gh):
    t = with_base(ctx)
    gh.view["baseRefName"] = "main"
    assert merge.after_checks(ctx, t.id, gh) == {"merged": URL}


def test_a_changed_target_branch_is_asked_about_by_name_and_merged_only_there(ctx, gh):
    t = with_base(ctx)
    gh.view["baseRefName"] = "production"
    out = merge.after_checks(ctx, t.id, gh)
    assert gh.merged == [] and any("production" in b and "main" in b for b in out["blocks"])
    [p] = ctx.pending_approvals(t.id)
    assert "into production" in p["preview"]
    ctx.resolve_approval(out["approval_id"], True)
    gh.view["baseRefName"] = "release"
    assert "release" in runner.run_pending(ctx, gh)[-1]["merge_refused"] and gh.merged == []


def test_an_approved_merge_into_the_named_branch_is_made(ctx, gh):
    t = with_base(ctx)
    gh.view["baseRefName"] = "production"
    ctx.resolve_approval(merge.after_checks(ctx, t.id, gh)["approval_id"], True)
    assert runner.run_pending(ctx, gh)[-1]["merged"] == URL


def test_a_target_branch_that_changes_after_the_check_is_not_merged_by_itself(ctx, gh):
    t = with_base(ctx)
    gh.view["baseRefName"] = "main"
    real = gh.api

    def api(path, headers=None):
        if path.endswith("/permission"):
            gh.view = {**gh.view, "baseRefName": "production"}
        return real(path, headers)

    gh.api = api
    out = merge.after_checks(ctx, t.id, gh)
    assert gh.merged == [] and "production" in out["blocks"][0]
