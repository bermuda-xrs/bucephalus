# ruff: noqa: F811
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from agent.github import checks, client as ghclient, intake, merge, pr as ghpr, runner
from agent.github.client import Resp
from agent.gitmode import GitModeError
from agent.kernel.tasks import load_task
from agent.security.origin import GITHUB
from test_github_intake import FakeGh, comment, gh_ctx, issue, tasks  # noqa: F401
from test_github_merge import FakeGh as MergeGh, HEAD, URL, asked, gtask as merge_task
from test_pr_open import _committed, _git, repo  # noqa: F401
from test_pr_push import gtask, watchers  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

STATEFUL_GH = r'''
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": a, "repo": os.environ.get("GH_REPO")}) + "\n")
state = json.load(open(os.environ["FAKE_GH_STATE"], encoding="utf-8"))
if a[:2] == ["pr", "list"]:
    if state.get("down"):
        print("error connecting to api.github.com", file=sys.stderr)
        sys.exit(1)
    rows = [r for r in state.get("prs", []) if r["state"] == "OPEN" and r["headRefName"] == a[a.index("--head") + 1]]
    print(rows[0]["url"] if "--jq" in a and rows else "" if "--jq" in a else json.dumps(rows))
elif a[:2] == ["pr", "view"]:
    row = next((r for r in state.get("prs", []) if r["url"] == a[2]), None)
    print(json.dumps(row)) if row else sys.exit(1)
elif a[:2] == ["pr", "create"]:
    if state.get("down"):
        print("error connecting to api.github.com", file=sys.stderr)
        sys.exit(1)
    print("https://github.example/o/r/pull/8")
elif a[0] == "api":
    sys.exit(1)
'''


@pytest.fixture
def gh(tmp_path, monkeypatch):
    fake, log, state = tmp_path / "gh_state.py", tmp_path / "gh_state.log", tmp_path / "gh_state.json"
    fake.write_text(STATEFUL_GH, encoding="utf-8")
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.setenv("FAKE_GH_STATE", str(state))
    monkeypatch.delenv("GH_REPO", raising=False)

    def calls(*head):
        rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [r for r in rows if tuple(r["argv"][:len(head)]) == head]
    calls.set = lambda **kw: state.write_text(json.dumps(kw), encoding="utf-8")
    calls.set()
    calls.client = ghclient.Gh(exe=(sys.executable, str(fake)))
    return calls


def pr_row(n, branch, cross=False, state="OPEN"):
    return {"url": f"https://github.example/o/r/pull/{n}", "isCrossRepository": cross, "headRefName": branch,
            "state": state}


def test_a_fork_pr_with_our_branch_name_is_never_taken_for_ours(ctx, repo, gh, watchers):
    root, _ = repo
    t = gtask(ctx)
    branch = _committed(ctx, t, root)
    gh.set(prs=[pr_row(66, branch, cross=True)])
    assert ghpr.pr_push(ctx, t, gh.client)["url"] == "https://github.example/o/r/pull/8"
    assert not gh("pr", "edit") and len(gh("pr", "create")) == 1


def test_our_own_open_pr_is_found_behind_a_newer_fork_pr(ctx, repo, gh, watchers):
    root, _ = repo
    t = gtask(ctx)
    branch = _committed(ctx, t, root)
    gh.set(prs=[pr_row(66, branch, cross=True), pr_row(3, branch)])
    assert ghpr.pr_push(ctx, t, gh.client)["url"] == "https://github.example/o/r/pull/3"
    assert not gh("pr", "create")
    assert merge.base_of(ctx.conn, t.id) == "main", "an adopted pull request has no other record of its target branch"


def test_the_stored_pr_address_is_used_before_the_branch_name(ctx, repo, gh, watchers):
    root, _ = repo
    t = gtask(ctx)
    branch = _committed(ctx, t, root)
    gh.set(prs=[pr_row(5, branch), pr_row(3, branch)])
    ctx.log.append(t.id, "pr.opened", {"url": pr_row(3, branch)["url"], "branch": branch, "head": "x"})
    assert ghpr.pr_push(ctx, t, gh.client)["url"] == "https://github.example/o/r/pull/3"
    assert not gh("pr", "list")


@pytest.mark.parametrize("stored", [{"cross": True}, {"state": "CLOSED"}, {"branch": "other"}])
def test_a_stored_pr_that_is_foreign_closed_or_on_another_branch_is_not_reused(ctx, repo, gh, watchers, stored):
    root, _ = repo
    t = gtask(ctx)
    branch = _committed(ctx, t, root)
    row = pr_row(3, stored.pop("branch", branch), **stored)
    gh.set(prs=[row])
    ctx.log.append(t.id, "pr.opened", {"url": row["url"], "branch": branch, "head": "x"})
    ctx.log.append(t.id, "github.repaired", {"round": 1})
    assert ghpr.pr_push(ctx, t, gh.client)["url"] == "https://github.example/o/r/pull/8"
    assert not gh("pr", "edit")


@pytest.mark.parametrize("change", [{"isCrossRepository": True}, {"isCrossRepository": None}])
def test_a_foreign_pr_is_neither_offered_for_merge_nor_merged(ctx, change):
    g = MergeGh()
    t = merge_task(ctx)
    g.view = {**g.view, **change}
    out = merge.after_checks(ctx, t.id, g)
    assert asked(ctx, t.id) == [] and g.merged == [] and "not ours" in out["merge"]
    out = merge.merge(ctx, t.id, g, URL, HEAD, "carol", auto=False)
    assert "not ours" in out["merge_refused"] and g.merged == [] and ("pr", "ready", URL) not in g.calls


def _scoped(ctx, root, seed):
    for name, text in seed.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(root, "add", "-A", *seed)
    _git(root, "commit", "-q", "-m", "seed")
    _git(root, "push", "-q", "origin", "main")
    t = gtask(ctx)
    t.contract.artifact_scope = [".github", "work"]
    ctx.conn.execute("UPDATE tasks SET contract_json=? WHERE id=?", (t.contract.model_dump_json(), t.id))
    return t


def test_moving_a_workflow_file_away_is_refused_at_the_push(ctx, repo, gh, watchers):
    root, _ = repo
    t = _scoped(ctx, root, {".github/workflows/ci.yml": "on: push\njobs: {}\n" * 5})
    (root / ".github/workflows/ci.yml").rename(root / "work" / "ci.yml")
    _committed(ctx, t, root)
    with pytest.raises(GitModeError, match=r"\.github/workflows/ci\.yml"):
        ghpr.pr_push(ctx, t, gh.client)


def test_a_workflow_file_with_an_accent_in_its_name_is_refused_at_the_push(ctx, repo, gh, watchers):
    root, _ = repo
    t = _scoped(ctx, root, {"work/seed.txt": "x\n"})
    _committed(ctx, t, root, ".github/workflows/d\u00e9ploy.yml")
    with pytest.raises(GitModeError, match="workflows"):
        ghpr.pr_push(ctx, t, gh.client)


def test_a_file_moved_out_of_github_blocks_the_automatic_merge(ctx):
    g = MergeGh()
    t = merge_task(ctx)
    g.files = [{"filename": "work/ci.yml", "previous_filename": ".github/workflows/ci.yml", "status": "renamed"}]
    out = merge.after_checks(ctx, t.id, g)
    assert g.merged == [] and any(".github/" in b for b in out["blocks"])


def approved_push(ctx, repo, gh):
    root, _ = repo
    ctx.config.github.mode = "manual"
    t = gtask(ctx)
    _committed(ctx, t, root)
    ctx.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (t.id,))
    aid = runner._deliver(ctx, gh.client, t)["approval_id"]
    ctx.resolve_approval(aid, True)
    return t, aid


def consumed(ctx, aid):
    return ctx.conn.execute("SELECT consumed_at FROM approvals WHERE id=?", (aid,)).fetchone()[0] is not None


def trouble(ctx):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE kind='github.trouble' ORDER BY created_at, rowid")]


def test_an_approved_push_that_fails_is_kept_and_made_later(ctx, repo, gh, watchers, monkeypatch):
    t, aid = approved_push(ctx, repo, gh)
    gh.set(down=True)
    out = runner.run_pending(ctx, gh.client)
    assert "connecting" in out[0]["push_failed"] and not consumed(ctx, aid)
    n = len(gh("pr", "list"))
    assert "push_waits" in runner.run_pending(ctx, gh.client)[0] and len(gh("pr", "list")) == n, "it waits first"
    now = time.time()
    for ahead in (130, 400):
        monkeypatch.setattr(runner.time, "time", lambda ahead=ahead: now + ahead)
        runner.run_pending(ctx, gh.client)
    assert len(gh("pr", "list")) == n + 2 and [f"retry {i} of 3" in t for i, t in enumerate(trouble(ctx), 1)] == [True] * 3, "told at every retry"
    gh.set()
    out = runner.run_pending(ctx, gh.client, hurry=True)
    assert out[0]["pushed"] == "https://github.example/o/r/pull/8" and consumed(ctx, aid)
    assert runner.run_pending(ctx, gh.client) == [] and len(gh("pr", "create")) == 1


@pytest.mark.parametrize("limit", [0, 2])
def test_an_approved_push_is_retried_up_to_the_users_limit_then_asked_again(ctx, repo, gh, watchers, limit):
    ctx.config.limits.max_retries = limit
    t, aid = approved_push(ctx, repo, gh)
    gh.set(down=True)
    for _ in range(limit):
        runner.run_pending(ctx, gh.client, hurry=True)
        assert not consumed(ctx, aid)
    out = runner.run_pending(ctx, gh.client, hurry=True)[0]
    assert consumed(ctx, aid) and "not tried again" in trouble(ctx)[-1]
    n = len(gh("pr", "list"))
    assert runner.run_pending(ctx, gh.client, hurry=True) == [] and len(gh("pr", "list")) == n
    gh.set()
    ctx.resolve_approval(out["approval_id"], True)
    assert runner.run_pending(ctx, gh.client)[0]["pushed"]


def test_a_push_refused_for_good_uses_the_approval_and_tells_the_user(ctx, repo, gh, watchers):
    t, aid = approved_push(ctx, repo, gh)
    (repo[0] / "work" / "a.txt").write_text("changed after the ask\n", encoding="utf-8")
    assert "not committed" in runner.run_pending(ctx, gh.client)[0]["push_refused"]
    assert consumed(ctx, aid) and "not committed" in trouble(ctx)[0]


def test_a_push_that_already_happened_is_not_made_again_after_a_restart(ctx, repo, gh, watchers, monkeypatch):
    t, aid = approved_push(ctx, repo, gh)
    real = runner.consume
    monkeypatch.setattr(runner, "consume", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh.client)
    monkeypatch.setattr(runner, "consume", real)
    assert runner.run_pending(ctx, gh.client)[0]["pushed"] and len(gh("pr", "create")) == 1


def test_a_push_with_an_unknown_result_is_asked_for_again_not_repeated(ctx, repo, gh, watchers, monkeypatch):
    t, aid = approved_push(ctx, repo, gh)
    real = runner.pr_push
    monkeypatch.setattr(runner, "pr_push", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.run_pending(ctx, gh.client)
    monkeypatch.setattr(runner, "pr_push", real)
    assert "push_waits" in runner.run_pending(ctx, gh.client)[0] and not consumed(ctx, aid), "another run may be at it"
    later = time.time() + 3600
    monkeypatch.setattr(runner.time, "time", lambda: later)
    out = runner.run_pending(ctx, gh.client)[0]
    assert consumed(ctx, aid) and out["approval_id"] != aid and not gh("pr", "create")
    reason = ctx.conn.execute("SELECT reason FROM approvals WHERE id=?", (out["approval_id"],)).fetchone()[0]
    assert "may or may not" in reason


def test_a_failed_push_does_not_repeat_a_password_from_the_remote_address(ctx, repo, gh, watchers):
    t, aid = approved_push(ctx, repo, gh)
    _git(repo[0], "remote", "set-url", "origin", "https://me:hunter2@127.0.0.1:1/o/r.git")
    out = runner.run_pending(ctx, gh.client)[0]
    assert "ls-remote failed" in out["push_failed"] and not consumed(ctx, aid)
    assert "hunter2" not in json.dumps(out) and "hunter2" not in "".join(trouble(ctx))


def test_an_automatic_push_that_fails_becomes_a_question(ctx, repo, gh, watchers):
    t = gtask(ctx)
    _committed(ctx, t, repo[0])
    gh.set(down=True)
    out = runner._deliver(ctx, gh.client, t)
    assert "connecting" in out["push_failed"] and out["approval_id"]


def test_an_approved_merge_is_kept_while_github_cannot_be_read(ctx):
    ctx.config.github.merge = "ask"
    g = MergeGh()
    t = merge_task(ctx)
    aid = merge.after_checks(ctx, t.id, g)["approval_id"]
    ctx.resolve_approval(aid, True)
    view, g.view = g.view, None
    assert "merge_failed" in runner.run_pending(ctx, g)[0] and not consumed(ctx, aid) and len(trouble(ctx)) == 1
    g.view = view
    assert runner.run_pending(ctx, g, hurry=True)[0]["merged"] == URL and consumed(ctx, aid)


class PollGh:
    def __init__(self, pages, perm="write"):
        self.pages, self.calls, self.perm = pages, [], perm

    def api(self, path, headers=None):
        self.calls.append((path, dict(headers or {})))
        if path.endswith("/permission"):
            return Resp(200, {}, {"permission": self.perm}) if isinstance(self.perm, str) else self.perm
        name, _, query = path.removeprefix("repos/").partition("/events")
        r = self.pages[name]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, Resp):
            return r
        n = int(query.rpartition("&page=")[2]) if "&page=" in query else 1
        return Resp(200, {"etag": f'"{n}"', **({"link": '<https://x>; rel="next"'} if n < len(r) else {})}, r[n - 1])

    def asked(self, name):
        return [c for c in self.calls if c[0].startswith(f"repos/{name}/events")]


def iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def assigned(i, number=5, at=None, repo="o/r", actor="alice"):
    return {"id": str(i), "type": "IssuesEvent", "actor": {"login": actor}, "repo": {"name": repo},
            "created_at": iso(at or time.time() + 5),
            "payload": {"action": "assigned", "assignee": {"login": "bucephalus-bot"},
                        "issue": {**issue()["issue"], "number": number}}}


def test_a_network_failure_ends_neither_the_poll_nor_the_loop(gh_ctx, monkeypatch):
    g = PollGh({"o/r": OSError("no network")})
    p = runner.Poller(gh_ctx, g)
    slept = []

    def sleep(s):
        slept.append(s)
        now = time.time() + s
        monkeypatch.setattr(runner.time, "time", lambda: now)
        if len(slept) == 2:
            g.pages["o/r"] = [[assigned(1, at=now)]]
        if len(slept) == 4:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        p.run(sleep)
    assert slept[0] < slept[1] and len(tasks(gh_ctx)) == 1
    unread = [t for t in trouble(gh_ctx) if "is not read" in t]
    assert len(unread) == 1 and "no network" in unread[0]


def test_an_error_while_running_tasks_does_not_end_the_loop(gh_ctx, monkeypatch):
    monkeypatch.setattr(runner, "run_pending", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model is down")))
    p = runner.Poller(gh_ctx, PollGh({"o/r": [[]]}))
    assert p.step() > 0 and p.step() > 0
    assert len(trouble(gh_ctx)) == 1 and "model is down" in trouble(gh_ctx)[0]


@pytest.mark.parametrize("answer", [Resp(403, {"retry-after": "900"}, None), Resp(404, {}, None), Resp(0, {}, {})])
def test_a_blocked_repository_does_not_stop_the_ones_after_it(gh_ctx, answer):
    for r in ("o/s", "o/t"):
        intake.allow(gh_ctx.conn, r, "repo")
    g = PollGh({"o/r": answer, "o/s": [[]], "o/t": [[]]})
    p = runner.Poller(gh_ctx, g)
    assert p.once() == gh_ctx.config.github.poll_interval_s
    p.once()
    assert [len(g.asked(r)) for r in ("o/r", "o/s", "o/t")] == [1, 2, 2], "only the blocked one waits"
    assert len(trouble(gh_ctx)) == 1


def test_every_page_of_events_is_read(gh_ctx):
    g = PollGh({"o/r": [[assigned(2, number=6)], [assigned(1, number=5)]]})
    runner.Poller(gh_ctx, g).once()
    assert len(tasks(gh_ctx)) == 2


def test_a_page_that_fails_loses_no_event(gh_ctx):
    g = PollGh({"o/r": [[assigned(2, number=6)], None]})
    p = runner.Poller(gh_ctx, g)
    p.once()
    assert tasks(gh_ctx) == [] and "o/r" not in p.etag
    g.pages["o/r"][1] = [assigned(1, number=5)]
    p.waits.ok("o/r")
    p.once()
    assert len(tasks(gh_ctx)) == 2


def test_the_first_poll_starts_nothing_from_old_events(gh_ctx):
    now = time.time()
    g = PollGh({"o/r": [[assigned(1, at=now - 3600)]]})
    runner.Poller(gh_ctx, g).once()
    assert tasks(gh_ctx) == []
    g.pages["o/r"] = [[assigned(2, number=6, at=now + 1), assigned(1, at=now - 3600)]]
    runner.Poller(gh_ctx, g).once()
    assert len(tasks(gh_ctx)) == 1, "what came after the first poll counts, also after a restart"


def test_an_event_without_a_readable_time_starts_nothing(gh_ctx):
    ev = {**assigned(1), "created_at": "soon"}
    runner.Poller(gh_ctx, PollGh({"o/r": [[ev]]})).once()
    assert tasks(gh_ctx) == []


def test_a_repository_added_again_does_not_start_what_happened_in_between(gh_ctx):
    g = PollGh({"o/r": [[]]})
    runner.Poller(gh_ctx, g).once()
    now = time.time()
    gh_ctx.conn.execute("UPDATE webhook_deliveries SET created_at=? WHERE hook='github:poll'", (now - 9000,))
    intake.deny(gh_ctx.conn, "o/r", "repo")
    intake.allow(gh_ctx.conn, "o/r", "repo")
    g.pages["o/r"] = [[assigned(1, at=now - 4000)]]
    runner.Poller(gh_ctx, g).once()
    assert tasks(gh_ctx) == []


def test_after_an_update_polling_goes_on_from_the_last_recorded_event(gh_ctx):
    now = time.time()
    gh_ctx.conn.execute("UPDATE channel_allowlist SET added_at=?", (now - 9000,))
    gh_ctx.conn.execute("INSERT INTO webhook_deliveries(hook, delivery_id, created_at) VALUES ('github','ev-1',?)",
                        (now - 5000,))
    page = [assigned(3, number=7, at=now - 3000), assigned(1, number=5, at=now - 5000),
            assigned(0, number=4, at=now - 7000)]
    runner.Poller(gh_ctx, PollGh({"o/r": [page]})).once()
    assert len(tasks(gh_ctx)) == 1, "the recorded one and the ones before it start nothing"


@pytest.mark.parametrize("order", ["poll first", "webhook first"])
def test_one_event_by_poll_and_by_webhook_starts_one_task(gh_ctx, order):
    now = time.time() + 5
    hook = issue()
    hook["issue"] = {**hook["issue"], "updated_at": iso(now + 2)}
    g = PollGh({"o/r": [[assigned(1, at=now)]]})
    steps = [lambda: runner.Poller(gh_ctx, g).once(), lambda: intake.handle(gh_ctx, g, "issues", "guid-1", hook)]
    for step in steps if order == "poll first" else reversed(steps):
        step()
    assert len(tasks(gh_ctx)) == 1


def test_a_comment_and_a_review_have_one_id_in_both_ways(gh_ctx):
    now = time.time() + 5
    said = {**comment("@bucephalus-bot go"), "issue": issue()["issue"]}
    said["comment"]["id"] = 71
    review = {**issue(action="submitted", actor="bob"), "review": {"id": 72, "body": "ok", "html_url": "u"},
              "pull_request": {"number": 9, "title": "t", "head": {"ref": "x"}}}
    page = [{"id": "1", "type": "IssueCommentEvent", "actor": {"login": "alice"}, "repo": {"name": "o/r"},
             "created_at": iso(now), "payload": said},
            {"id": "2", "type": "PullRequestReviewEvent", "actor": {"login": "bob"}, "repo": {"name": "o/r"},
             "created_at": iso(now), "payload": {**review, "action": "created"}}]
    g = PollGh({"o/r": [page]})
    runner.Poller(gh_ctx, g).once()
    assert intake.handle(gh_ctx, g, "issue_comment", "guid-1", said) == {"action": "duplicate"}
    assert intake.handle(gh_ctx, g, "pull_request_review", "guid-2", review) == {"action": "duplicate"}
    assert len(tasks(gh_ctx)) == 1


def test_assigning_again_later_is_a_new_event(gh_ctx):
    now = time.time() + 5
    g = PollGh({"o/r": [[assigned(2, at=now + 600), assigned(1, at=now)]]})
    runner.Poller(gh_ctx, g).once()
    assert len(tasks(gh_ctx)) == 2


@pytest.mark.parametrize("sender", ["bucephalus-bot", "bucephalus-bot[bot]", "owner"])
def test_a_failed_check_on_our_own_push_is_acted_on_whoever_github_names(gh_ctx, monkeypatch, sender):
    from test_github_repair import failed, open_task

    ctx, tid, g = open_task(gh_ctx, monkeypatch)
    foreign = {**failed(ctx, tid, sha="c" * 40), "sender": {"login": sender}}
    assert intake.handle(ctx, g, "check_suite", "c0", foreign)["action"] == "dropped"
    out = intake.handle(ctx, g, "check_suite", "c1", {**failed(ctx, tid), "sender": {"login": sender}})
    assert (out["action"], out["task_id"]) == ("reopened", tid)


def test_a_repair_round_is_open_before_the_task_can_run(gh_ctx, monkeypatch):
    from agent.kernel import tasks as ktasks
    from test_github_repair import open_task, review

    ctx, tid, g = open_task(gh_ctx, monkeypatch)
    seen, real = [], ktasks.reopen
    monkeypatch.setattr(ktasks, "reopen", lambda c, log, *a: seen.append(log.has(tid, "github.repair")) or real(c, log, *a))
    assert intake.handle(ctx, g, "pull_request_review_comment", "r1", review(tid))["action"] == "reopened"
    assert seen == [True]


def test_an_event_whose_handling_fails_once_is_handled_the_next_time(gh_ctx, monkeypatch):
    from agent.control import files

    real, g = files.drop, FakeGh({"alice": "write"})
    monkeypatch.setattr(files, "drop", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        intake.handle(gh_ctx, g, "issues", "d1", issue())
    assert [load_task(gh_ctx.conn, t).status.value for (t,) in tasks(gh_ctx)] == ["failed"]
    monkeypatch.setattr(files, "drop", real)
    assert intake.handle(gh_ctx, g, "issues", "d1", issue())["action"] == "task"
    assert intake.handle(gh_ctx, g, "issues", "d1", issue())["action"] == "duplicate"


def test_a_failed_start_leaves_no_worktree_or_branch(gh_ctx, monkeypatch):
    from agent.control import files

    root = gh_ctx.config.root
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "base"], check=True)
    gh_ctx.config.git_mode = True
    monkeypatch.setattr(files, "drop", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        intake.handle(gh_ctx, FakeGh({"alice": "write"}), "issues", "d1", issue())
    assert _git(root, "branch", "--list", "bucephalus/*") == ""
    assert _git(root, "worktree", "list").count("\n") == 0


@pytest.mark.parametrize("perm", [Resp(0, {}, {}), Resp(502, {}, None), Resp(403, {"x-ratelimit-remaining": "0"}, None)])
def test_an_event_is_kept_when_the_write_access_cannot_be_read(gh_ctx, perm):
    g = PollGh({"o/r": [[assigned(1)]]}, perm=perm)
    p = runner.Poller(gh_ctx, g)
    p.once()
    p.once()
    assert tasks(gh_ctx) == [] and len(trouble(gh_ctx)) == 1
    assert len([c for c in g.calls if c[0].endswith("/permission")]) == 1, "it waits before it tries that event again"
    g.perm = "write"
    p.waits.ok("ev-1")
    p.once()
    assert len(tasks(gh_ctx)) == 1


def test_one_event_that_keeps_failing_does_not_hold_the_others(gh_ctx, monkeypatch):
    real = intake.handle
    monkeypatch.setattr(runner, "handle", lambda c, g, e, d, p, **k: (_ for _ in ()).throw(RuntimeError("bad"))
                        if d == "ev-1" else real(c, g, e, d, p, **k))
    runner.Poller(gh_ctx, PollGh({"o/r": [["odd", assigned(2, number=6), assigned(1)]]})).once()
    assert len(tasks(gh_ctx)) == 1


def test_a_webhook_that_fails_answers_with_an_error_and_tells_the_user_once(gh_ctx, monkeypatch):
    from agent.control import webhooks
    from test_github_intake import sign

    out = webhooks.create(gh_ctx, "gh", "github events", "work", kind="github")
    body = json.dumps(issue()).encode()
    real = intake.classify
    monkeypatch.setattr(intake, "classify", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    for d in ("d-1", "d-2"):
        hdr = {"x-github-event": "issues", "x-github-delivery": d, "x-hub-signature-256": sign(out["secret"], body)}
        with pytest.raises(webhooks.Refused) as e:
            webhooks.receive_github(gh_ctx, "gh", hdr, body, PollGh({}))
        assert e.value.status == 503
    assert len(trouble(gh_ctx)) == 1
    monkeypatch.setattr(intake, "classify", real)
    assert webhooks.receive_github(gh_ctx, "gh", hdr, body, PollGh({}))["action"] == "kept", "sent again, it works"


def test_an_event_another_process_is_handling_is_not_handled_twice(gh_ctx):
    g, inner = PollGh({"o/r": [[assigned(1)]]}), []
    real = g.api

    def api(path, headers=None):
        if path.endswith("/permission") and not inner:
            inner.append(0)
            p = runner.Poller(gh_ctx, g)
            p.once()
            inner[0] = ("o/r" in p.etag, len(tasks(gh_ctx)))
        return real(path, headers)

    g.api = api
    runner.Poller(gh_ctx, g).once()
    assert inner == [(False, 0)], "it is left alone, and looked at again on the next poll"
    assert len(tasks(gh_ctx)) == 1


@pytest.mark.parametrize("when", ["before the task is ready", "after the task is ready"])
def test_an_event_cut_off_by_a_crash_starts_exactly_one_task(gh_ctx, monkeypatch, when):
    g = FakeGh({"alice": "write"})
    name = "set_status" if when.startswith("before") else "_settle"
    monkeypatch.setattr(intake, name, lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(intake, "_undo", lambda *a: None)
    with pytest.raises(KeyboardInterrupt):
        intake.handle(gh_ctx, g, "issues", "d1", issue())
    monkeypatch.undo()
    assert intake.handle(gh_ctx, g, "issues", "d1", issue())["action"] == "busy"
    gh_ctx.conn.execute("UPDATE webhook_deliveries SET created_at=created_at-3600")
    intake.handle(gh_ctx, g, "issues", "d1", issue())
    live = [t for (t,) in tasks(gh_ctx) if load_task(gh_ctx.conn, t).status.value == "pending"]
    assert len(live) == 1


def test_no_runner_sees_a_new_task_before_its_file_and_event_exist(gh_ctx, monkeypatch):
    from agent.control import files

    seen, real = [], files.drop

    def drop(ctx, task, *a):
        seen.append(ctx.conn.execute("SELECT COUNT(*) FROM tasks WHERE origin=? AND status='pending'",
                                     (GITHUB,)).fetchone()[0])
        return real(ctx, task, *a)

    monkeypatch.setattr(files, "drop", drop)
    out = intake.handle(gh_ctx, FakeGh({"alice": "write"}), "issues", "d1", issue())
    assert seen == [0] and load_task(gh_ctx.conn, out["task_id"]).status.value == "pending"


def runs(*names, bad=()):
    return [{"name": n, "status": "completed", "conclusion": "failure" if n in bad else "success"} for n in names]


class ChecksGh:
    def __init__(self, *pages, total=None):
        self.pages, self.total, self.calls = pages, total, []

    def api(self, path, headers=None):
        self.calls.append(path)
        n = int(path.rpartition("page=")[2]) if "page=" in path else 1
        r = self.pages[min(n, len(self.pages)) - 1]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, Resp):
            return r
        more = {"link": '<https://x>; rel="next"'} if n < len(self.pages) else {}
        return Resp(200, more, {"check_runs": r, **({"total_count": self.total} if self.total else {})})


def test_a_failed_check_on_the_second_page_is_seen(gh_ctx, task):
    g = ChecksGh(runs(*(f"c{i}" for i in range(30))), runs("last", bad=["last"]))
    out = checks.watch(gh_ctx, task.id, "b", g, sleep=lambda s: pytest.fail("all checks are complete"))
    assert (out["result"], out["failed"], out["checks"]) == ("failed", ["last"], 31)


@pytest.mark.parametrize("g", [ChecksGh(runs("a"), Resp(502, {}, None)), ChecksGh(runs("a"), total=2),
                               ChecksGh(OSError("no network"))])
def test_checks_that_were_not_all_read_never_pass(gh_ctx, task, g):
    clock = iter([0, 1, 10**6, 10**7])
    assert checks.watch(gh_ctx, task.id, "b", g, sleep=lambda s: None, clock=lambda: next(clock))["result"] == "timed out"


def test_every_gh_call_of_a_push_names_the_repository_it_pushes_to(ctx, repo, gh, watchers, monkeypatch):
    root, remote = repo
    monkeypatch.setenv("GH_REPO", "upstream/r")
    _git(root, "remote", "set-url", "origin", "https://github.com/o/r.git")
    _git(root, "config", f"url.{remote.as_uri()}.insteadOf", "https://github.com/o/r.git")
    t = gtask(ctx)
    _committed(ctx, t, root)
    ghpr.pr_push(ctx, t, gh.client)
    assert gh() and {c["repo"] for c in gh()} == {"o/r"}


def test_an_attended_pr_in_a_fork_is_opened_in_the_repository_of_the_named_remote(ctx, task, repo, gh):
    root, remote = repo
    _git(root, "remote", "add", "fork", "git@github.com:me/r.git")
    _git(root, "config", f"url.{remote.as_uri()}.insteadOf", "git@github.com:me/r.git")
    _committed(ctx, task, root)
    ghpr.pr_open(ctx, task, gh.client, remote="fork")
    assert {c["repo"] for c in gh()} == {"me/r"}


def test_the_watcher_asks_about_the_named_repository(ctx, repo, gh, monkeypatch):
    seen = []
    monkeypatch.setattr(checks, "start_watcher", lambda c, t, b, client, **k: seen.append(client.env()["GH_REPO"]))
    root, remote = repo
    _git(root, "remote", "set-url", "origin", "https://github.com/o/r.git")
    _git(root, "config", f"url.{remote.as_uri()}.insteadOf", "https://github.com/o/r.git")
    t = gtask(ctx)
    _committed(ctx, t, root)
    ghpr.pr_push(ctx, t, gh.client)
    assert seen == ["o/r"] and os.environ.get("GH_REPO") != "o/r"


@pytest.mark.parametrize("states,merged", [(["UNKNOWN", "UNKNOWN", "CLEAN"], True), (["UNKNOWN"] * 99, False),
                                           (["UNKNOWN", "BLOCKED"], False)])
def test_an_unknown_merge_state_is_asked_again_for_up_to_a_minute(ctx, monkeypatch, states, merged):
    g, slept = MergeGh(), []
    t = merge_task(ctx)
    monkeypatch.setattr(time, "sleep", slept.append)
    left, real = iter(states), g.run

    def run(*args, stdin=None):
        if args[:2] == ("pr", "view") and not g.view["isDraft"]:
            g.view = {**g.view, "mergeStateStatus": next(left, states[-1])}
        return real(*args, stdin=stdin)

    g.run = run
    out = merge.after_checks(ctx, t.id, g)
    assert ("merged" in out) is merged and slept and sum(slept) <= 60
