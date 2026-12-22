from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from agent import gitmode
from agent.execute.loop.outcome import git_commit
from agent.github import client
from agent.github.pr import pr_open
from agent.gitmode import GitModeError
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, TaskContract

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

FAKE_GH = r'''
import json, os, sys
log = os.environ["FAKE_GH_LOG"]
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": "" if sys.argv[1] == "api" else sys.stdin.read()}) + "\n")
if sys.argv[1] == "api":
    if os.environ.get("FAKE_GH_PROTECTED"):
        print("true")
        sys.exit(0)
    sys.exit(1)
print("https://github.example/o/r/pull/7")
'''


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def gh(tmp_path, monkeypatch):
    fake = tmp_path / "fake_gh.py"
    fake.write_text(FAKE_GH, encoding="utf-8")
    log = tmp_path / "gh.log"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.delenv("FAKE_GH_PROTECTED", raising=False)

    def calls():
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    calls.client = client.Gh(exe=(sys.executable, str(fake)))
    return calls


@pytest.fixture
def repo(ctx, workspace, tmp_path):
    root = workspace.parent
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (workspace / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "work/base.txt")
    _git(root, "commit", "-q", "-m", "base")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-q", "origin", "main")
    ctx.config.git_mode = True
    ctx.config.display_name = "alice"
    return root, remote


def _committed(ctx, task, root, name="work/a.txt"):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("from the task\n", encoding="utf-8")
    git_commit(ctx, task)
    return f"bucephalus/{task.id}"


def test_a_finished_task_opens_a_draft_pr_and_records_its_url(ctx, task, repo, gh):
    root, remote = repo
    branch = _committed(ctx, task, root)
    out = pr_open(ctx, task, gh.client)
    assert out["url"] == "https://github.example/o/r/pull/7"
    assert _git(remote, "rev-parse", branch) == _git(root, "rev-parse", branch)
    create = [c for c in gh() if c["argv"][:2] == ["pr", "create"]]
    assert len(create) == 1 and "--draft" in create[0]["argv"]
    argv = create[0]["argv"]
    assert argv[argv.index("--head") + 1] == branch and argv[argv.index("--base") + 1] == "main"
    assert not any(c["argv"][:2] == ["auth", "token"] for c in gh())
    ev = [json.loads(r[0]) for r in ctx.conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND type='pr.opened'", (task.id,))]
    assert ev and ev[0]["url"] == out["url"] and ev[0]["who"]["push_approved_by"] == "alice"
    assert ev[0]["head"] == _git(root, "rev-parse", branch)


def test_the_push_has_no_force_and_exactly_one_refspec(ctx, task, repo, gh, monkeypatch):
    root, _ = repo
    branch = _committed(ctx, task, root)
    seen = []
    real = gitmode.git

    def spy(where, *args, **kw):
        seen.append(args)
        return real(where, *args, **kw)
    monkeypatch.setattr(gitmode, "git", spy)
    pr_open(ctx, task, gh.client)
    pushes = [a[a.index("push"):] for a in seen if "push" in a]
    assert len(pushes) == 1
    rest = pushes[0][1:]
    assert not any(x.startswith("-f") or x.startswith("--force") or x == "--mirror" or x == "--all" for x in rest)
    refspecs = [x for x in rest if not x.startswith("-")][1:]
    assert refspecs == [f"refs/heads/{branch}:refs/heads/{branch}"]


@pytest.mark.parametrize("origin", ["telegram", "webhook", "schedule"])
def test_a_channel_or_schedule_task_is_refused(ctx, repo, gh, origin):
    root, _ = repo
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1, seconds=60),
                    origin=origin)
    _committed(ctx, t, root)
    with pytest.raises(GitModeError, match=origin):
        pr_open(ctx, t, gh.client)
    assert gh() == []


def test_a_dirty_worktree_is_refused(ctx, task, repo, gh):
    root, _ = repo
    _committed(ctx, task, root)
    (root / "work" / "a.txt").write_text("changed after the commit\n", encoding="utf-8")
    with pytest.raises(GitModeError, match="not committed"):
        pr_open(ctx, task, gh.client)


def test_a_branch_other_than_the_tasks_is_refused(ctx, task, repo, gh):
    root, _ = repo
    _committed(ctx, task, root)
    for other in ("feature/x", "main", "bucephalus/t_other"):
        with pytest.raises(GitModeError, match="not this task's branch"):
            pr_open(ctx, task, gh.client, branch=other)


def test_no_commit_means_nothing_to_push(ctx, task, repo, gh):
    with pytest.raises(GitModeError, match="no commit"):
        pr_open(ctx, task, gh.client)


def test_the_default_branch_as_target_is_refused(ctx, task, repo, gh):
    root, remote = repo
    branch = _committed(ctx, task, root)
    _git(root, "push", "-q", "origin", f"{branch}:{branch}")
    _git(remote, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    with pytest.raises(GitModeError, match="default branch"):
        pr_open(ctx, task, gh.client)


def test_a_protected_branch_is_refused(ctx, task, repo, gh, monkeypatch):
    root, _ = repo
    _committed(ctx, task, root)
    monkeypatch.setenv("FAKE_GH_PROTECTED", "1")
    with pytest.raises(GitModeError, match="protected"):
        pr_open(ctx, task, gh.client)
    assert not any(c["argv"][:2] == ["pr", "create"] for c in gh())


def test_a_diff_touching_workflows_is_refused_with_the_reason(ctx, repo, gh):
    root, remote = repo
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work", ".github"]),
                    Budget(usd=1, seconds=60))
    branch = _committed(ctx, t, root, ".github/workflows/ci.yml")
    with pytest.raises(GitModeError, match=r"\.github/workflows/ci\.yml"):
        pr_open(ctx, t, gh.client)
    assert subprocess.run(["git", "-C", str(remote), "rev-parse", "--verify", "-q", branch],
                          capture_output=True).returncode != 0


def _body(gh):
    return next(c for c in gh() if c["argv"][:2] == ["pr", "create"])["stdin"]


def test_the_body_has_progress_and_verdict_when_present(ctx, task, repo, gh):
    root, _ = repo
    _committed(ctx, task, root)
    d = ctx.config.resolve_state("runs") / task.id
    d.mkdir(parents=True)
    (d / "progress.md").write_text("- [x] item one\n", encoding="utf-8")
    ctx.log.append(task.id, "verify.failed", {"verifier": "judge", "score": 0.0, "detail": "judge: fail, too early"})
    ctx.log.append(task.id, "verify.passed", {"verifier": "judge", "score": 1.0, "detail": "judge: pass, all checks hold"})
    ctx.log.append(task.id, "verify.passed", {"verifier": "pytest", "score": 1.0, "detail": ""})
    pr_open(ctx, task, gh.client)
    body = _body(gh)
    for want in ("test goal", "## Progress", "item one", "## Verdict", "judge: pass", "## Checks", "pytest: passed",
                 "## Who", "Requested-by: alice", "Agent: Bucephalus", "Bucephalus"):
        assert want in body, want
    assert "too early" not in body and "all checks hold" not in body


def test_the_body_omits_progress_and_verdict_cleanly_when_absent(ctx, task, repo, gh):
    root, _ = repo
    _committed(ctx, task, root)
    pr_open(ctx, task, gh.client)
    body = _body(gh)
    assert "## Progress" not in body and "## Verdict" not in body and "None" not in body
    assert "## Goal" in body and "## Who" in body


def test_no_at_sign_reaches_the_body_or_the_trailers(ctx, repo, gh):
    root, _ = repo
    ctx.config.display_name = "@alice"
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="fix it for @bob", artifact_scope=["work"]),
                    Budget(usd=1, seconds=60))
    branch = _committed(ctx, t, root)
    assert "@" not in _git(root, "log", "-1", "--format=%B", branch)
    pr_open(ctx, t, gh.client)
    assert "@" not in _body(gh) and "alice" in _body(gh)


def test_the_cli_has_a_pr_subcommand():
    from agent.cli import build_parser

    args = build_parser().parse_args(["pr", "t_abc"])
    assert args.cmd == "pr" and args.task_id == "t_abc"


def _api(ctx):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1")
    c.headers["Authorization"] = "Bearer " + app.state.token
    return c


def test_the_console_offers_and_opens_the_draft_pr(ctx, task, repo, gh, monkeypatch):
    monkeypatch.setattr(client, "GH", gh.client.exe)
    api = _api(ctx)
    assert api.get(f"/tasks/{task.id}").json()["pr"] == {"url": None, "committed": False, "offerable": False}
    assert api.post(f"/tasks/{task.id}/pr").status_code == 409
    _committed(ctx, task, repo[0])
    assert api.get(f"/tasks/{task.id}").json()["pr"] == {"url": None, "committed": True, "offerable": True}
    r = api.post(f"/tasks/{task.id}/pr")
    assert r.status_code == 200 and r.json()["url"] == "https://github.example/o/r/pull/7"
    assert api.get(f"/tasks/{task.id}").json()["pr"] == {"url": r.json()["url"], "committed": True, "offerable": False}


def test_the_page_has_the_open_pr_button():
    from test_console_reskin_guards import UI, _calls

    assert ("POST", "/tasks/{}/pr") in _calls(UI)
    assert "Open draft PR" in UI


def _offer(ctx, task_id: str) -> str:
    from io import StringIO

    from rich.console import Console

    from agent import cli

    out = StringIO()
    cli._offer_pr(ctx, Console(file=out, width=200), task_id)
    return out.getvalue().strip()


def test_the_offer_appears_only_after_a_commit(ctx, task, repo):
    from agent.github.pr import pr_state

    assert not pr_state(ctx.conn, task.id).offerable and _offer(ctx, task.id) == ""
    _committed(ctx, task, repo[0])
    assert pr_state(ctx.conn, task.id).offerable
    assert _offer(ctx, task.id) == f"open a draft PR: bucephalus pr {task.id}"


@pytest.mark.parametrize("event", ["pr.opened", "pr.pushed"])
def test_the_offer_stops_once_a_pr_is_open(ctx, task, repo, event):
    from agent.github.pr import PrState, pr_state

    _committed(ctx, task, repo[0])
    url = "https://github.example/o/r/pull/7"
    ctx.log.append(task.id, event, {"url": url, "branch": f"bucephalus/{task.id}"})
    assert pr_state(ctx.conn, task.id) == PrState(committed=True, url=url)
    assert not pr_state(ctx.conn, task.id).offerable and _offer(ctx, task.id) == ""
