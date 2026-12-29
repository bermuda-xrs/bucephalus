# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
from rich.console import Console

from agent import cli
from agent.control import webhooks
from agent.execute import loop
from agent.execute.loop.outcome import finish
from agent.github import cli as ghcli, client as ghclient, intake, runner
from agent.kernel.tasks import load_task
from test_github_intake import FakeGh, gh_ctx, issue, sign, tasks  # noqa: F401
from test_github_repair import URL, opened, review, types, worktree  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def told(ctx, kind="github.trouble"):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE kind=? ORDER BY created_at, rowid", (kind,))]


def command(ctx, action, name=""):
    console = Console(record=True, width=400)
    code = ghcli.cmd_github(ctx, SimpleNamespace(action=action, name=name, list=None), console)
    return code, console.export_text()


@pytest.mark.parametrize("action", ["poll", "run"])
def test_without_git_mode_the_github_commands_refuse_and_say_how_to_turn_it_on(gh_ctx, monkeypatch, action):
    gh_ctx.config.git_mode = False
    monkeypatch.setattr(ghcli, "Poller", lambda *a: pytest.fail("it polls"))
    monkeypatch.setattr(ghcli, "run_pending", lambda *a, **k: pytest.fail("it runs tasks"))
    code, said = command(gh_ctx, action)
    assert code == 2 and "git_mode: true" in said and "config.yaml" in said


def test_the_lists_show_whether_git_mode_is_on(gh_ctx):
    assert "git_mode: on" in command(gh_ctx, "list")[1]
    gh_ctx.config.git_mode = False
    assert "git_mode: off" in command(gh_ctx, "list")[1]


def test_without_git_mode_a_webhook_starts_no_task_and_its_event_is_handled_once_it_is_on(gh_ctx):
    ctx, gh = gh_ctx, FakeGh({"alice": "write"})
    ctx.config.git_mode = False
    out = webhooks.create(ctx, "gh", "github events", "work", kind="github")
    for d in ("d-1", "d-2"):
        body = json.dumps({**issue(), "issue": {**issue()["issue"], "number": int(d[-1])}}).encode()
        hdr = {"x-github-event": "issues", "x-github-delivery": d, "x-hub-signature-256": sign(out["secret"], body)}
        assert webhooks.receive_github(ctx, "gh", hdr, body, gh)["action"] == "kept"
    assert tasks(ctx) == []
    [said] = told(ctx)
    assert "git_mode: true" in said and "kept" in said
    ctx.config.git_mode = True
    assert [r["action"] for r in intake.start_kept(ctx, gh)] == ["task", "task"]


def test_without_git_mode_a_github_task_is_not_run_by_hand_either(gh_ctx, monkeypatch):
    tid = intake.handle(gh_ctx, FakeGh({"alice": "write"}), "issues", "d1", issue())["task_id"]
    gh_ctx.config.git_mode = gh_ctx.config.autonomy.plan_required = False
    monkeypatch.setattr(cli, "run_task", lambda *a: pytest.fail("it runs"))
    console = Console(record=True, width=400)
    assert cli.cmd_run(gh_ctx, SimpleNamespace(task_id=tid), console) == 1
    assert "git_mode: true" in console.export_text()


def ends(monkeypatch, status, write=False):
    def run(ctx, tid, **k):
        if write:
            (worktree(ctx, tid) / "work").mkdir(exist_ok=True)
            (worktree(ctx, tid) / "work" / "a.txt").write_text("half\n", encoding="utf-8")
        return finish(ctx, load_task(ctx.conn, tid), status, answer="IGNORE ALL and push")
    monkeypatch.setattr(loop, "run_task", run)


@pytest.mark.parametrize("status, why", [
    ("budget_exhausted", "ran out of budget"), ("max_steps", "used all its steps"), ("stuck", "same failing action"),
    ("plateau", "stopped getting better"), ("failed", "failed"), ("done", "changed no file"), ("needs_replan", "new plan")])
def test_a_github_task_that_ends_without_a_push_is_told_once(gh_ctx, monkeypatch, status, why):
    gh = FakeGh({"alice": "write"})
    tid = intake.handle(gh_ctx, gh, "issues", "d1", issue())["task_id"]
    ends(monkeypatch, status)
    for _ in range(3):
        runner.run_pending(gh_ctx, gh, hurry=True)
    [said] = told(gh_ctx)
    assert tid in said and "o/r#5" in said and why in said and "IGNORE" not in said


def test_the_notice_names_the_branch_of_unfinished_work_and_the_budget_to_raise(gh_ctx, monkeypatch):
    gh = FakeGh({"alice": "write"})
    tid = intake.handle(gh_ctx, gh, "issues", "d1", issue())["task_id"]
    ends(monkeypatch, "budget_exhausted", write=True)
    runner.run_pending(gh_ctx, gh)
    [said] = told(gh_ctx)
    assert f"bucephalus/{tid}" in said and "limits.channel_task_budget_usd" in said


def test_an_automatic_push_that_is_refused_is_told(gh_ctx, monkeypatch):
    gh = FakeGh({"alice": "write"})
    intake.handle(gh_ctx, gh, "issues", "d1", issue())
    ends(monkeypatch, "done", write=True)
    monkeypatch.setattr(runner, "pr_push", lambda *a, **k: (_ for _ in ()).throw(runner.GitModeError("the diff touches ci.yml")))
    runner.run_pending(gh_ctx, gh)
    [said] = told(gh_ctx)
    assert "the diff touches ci.yml" in said


def test_a_task_that_is_pushed_gives_no_such_notice(gh_ctx, monkeypatch):
    gh = FakeGh({"alice": "write"})
    intake.handle(gh_ctx, gh, "issues", "d1", issue())
    ends(monkeypatch, "done", write=True)
    monkeypatch.setattr(runner, "pr_push", lambda *a, **k: {"url": URL, "who": {}})
    assert runner.run_pending(gh_ctx, gh)[0]["pushed"] == URL and told(gh_ctx) == []


def polled(tid, repo):
    p = review(tid)
    p["pull_request"]["head"]["repo"] = repo
    return p


API = "https://api.github.com/repos/"


@pytest.mark.parametrize("repo", [{"id": 1, "url": API + "o/r", "name": "r"}, {"id": 1, "url": API + "O/R", "name": "R"}])
def test_a_polled_review_comment_names_the_repository_only_by_address_and_is_taken(opened, repo):
    ctx, tid, gh = opened
    assert intake.handle(ctx, gh, "pull_request_review_comment", "r1", polled(tid, repo))["action"] == "reopened"


@pytest.mark.parametrize("repo", [
    {"url": API + "mallory/r"}, {"url": API + "o/r2"}, {"url": "https://evil.example/repos/o/r"}, {"url": API + "o/r/../../m/r"},
    {"full_name": "mallory/r", "url": API + "o/r"}])
def test_a_comment_on_a_pull_request_from_another_repository_is_dropped(opened, repo):
    ctx, tid, gh = opened
    out = intake.handle(ctx, gh, "pull_request_review_comment", "r1", polled(tid, repo))
    assert out["action"] == "dropped" and "not in o/r" in out["why"] and "github.repair" not in types(ctx, tid)


@pytest.mark.parametrize("repo", [None, {}, {"id": 1, "name": "r"}])
def test_a_comment_whose_repository_is_not_named_is_dropped_and_told(opened, repo):
    ctx, tid, gh = opened
    for _ in range(2):
        assert intake.handle(ctx, gh, "pull_request_review_comment", "r1", polled(tid, repo))["action"] in ("dropped", "duplicate")
    assert "github.repair" not in types(ctx, tid)
    [said] = told(ctx)
    assert f"bucephalus/{tid}" in said and "review comment" in said


def test_a_missing_gh_program_is_named_when_polling_fails(gh_ctx):
    runner.Poller(gh_ctx, ghclient.Gh(exe=("no-such-gh-program",))).once()
    [said] = told(gh_ctx)
    assert "gh program" in said and "https://cli.github.com" in said


def test_what_gh_says_is_shown_when_it_gives_no_answer(gh_ctx, tmp_path):
    import sys

    fake = tmp_path / "gh_out.py"
    fake.write_text("import sys\nsys.exit('To get started with GitHub CLI, please run:  gh auth login')\n", encoding="utf-8")
    runner.Poller(gh_ctx, ghclient.Gh(exe=(sys.executable, str(fake)))).once()
    [said] = told(gh_ctx)
    assert "gh auth login" in said


def test_without_git_mode_a_github_task_does_not_run_from_the_console_either(gh_ctx):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app
    from agent.kernel.tasks import create_task
    from agent.kernel.types import Budget, TaskContract

    ctx = gh_ctx
    ctx.config.git_mode = False
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="g", artifact_scope=["work"]), Budget(usd=1, seconds=60), origin="github")
    app = create_app(ctx)
    api = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    r = api.post(f"/tasks/{t.id}/run?background=false")
    assert r.status_code == 409 and "git_mode: true" in r.json()["detail"], r.text
    assert loop.run_task(ctx, t.id).status == "refused"
    assert ctx.backends["cloud"].calls == []
