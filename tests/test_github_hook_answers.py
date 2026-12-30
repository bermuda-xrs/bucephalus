# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import time

import pytest

from agent.control import webhooks
from agent.github import client as ghclient, intake
from test_github_intake import FakeGh, comment, drops, gh_ctx, issue, sign, tasks  # noqa: F401
from test_pr_open import _git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def hook_secret(ctx):
    return webhooks.create(ctx, "gh", "github events", "work", kind="github")["secret"]


def post(ctx, gh, payload, delivery, key, event="issues"):
    body = json.dumps(payload).encode()
    hdr = {"x-github-event": event, "x-github-delivery": delivery, "x-hub-signature-256": sign(key, body)}
    return webhooks.receive_github(ctx, "gh", hdr, body, gh)


def asked(gh):
    return [p for p, _ in gh.calls if p.endswith("/permission")]


def told(ctx):
    return [json.loads(r[0])["text"] for r in ctx.conn.execute(
        "SELECT detail_json FROM notifications WHERE kind='github.trouble' ORDER BY created_at, rowid")]


def numbered(n, actor="alice"):
    p = issue(actor=actor)
    p["issue"] = {**p["issue"], "number": n}
    return p


def test_a_webhook_keeps_a_task_event_without_github_or_git_and_start_kept_starts_it(gh_ctx):
    gh, key = FakeGh({"alice": "write"}), hook_secret(gh_ctx)
    assert post(gh_ctx, gh, issue(), "d-1", key)["action"] == "kept"
    assert tasks(gh_ctx) == [] and asked(gh) == []
    assert "bucephalus/" not in _git(gh_ctx.config.root, "worktree", "list")
    [said] = told(gh_ctx)
    assert "by webhook" in said and "alice" in said and "o/r" in said and "github poll" in said
    row = gh_ctx.conn.execute("SELECT tries, next_at FROM github_kept").fetchone()
    assert row[0] == 0 and row[1] <= time.time()
    out = intake.start_kept(gh_ctx, gh)
    assert out[0]["action"] == "task" and out[0]["kept_event"] == "d-1"
    assert len(tasks(gh_ctx)) == 1 and asked(gh)
    assert "bucephalus/" in _git(gh_ctx.config.root, "worktree", "list")
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0


def test_a_webhook_still_drops_and_notifies_at_once(gh_ctx):
    gh, key = FakeGh({"alice": "write"}), hook_secret(gh_ctx)
    assert post(gh_ctx, gh, issue(repo="x/y"), "d-x", key)["action"] == "dropped"
    assert post(gh_ctx, gh, issue(action="opened", actor="mallory"), "d-n", key)["action"] == "notified"
    assert post(gh_ctx, gh, comment("no mention"), "d-c", key, event="issue_comment")["action"] == "dropped"
    assert post(gh_ctx, gh, issue(), "d-t", key)["action"] == "kept"
    assert tasks(gh_ctx) == [] and asked(gh) == [] and drops(gh_ctx)


def test_the_same_webhook_delivery_starts_one_task(gh_ctx):
    gh, key = FakeGh({"alice": "write"}), hook_secret(gh_ctx)
    assert post(gh_ctx, gh, issue(), "d-1", key)["action"] == "kept"
    assert post(gh_ctx, gh, issue(), "d-1", key)["action"] == "duplicate"
    assert intake.start_kept(gh_ctx, gh)[0]["action"] == "task"
    assert post(gh_ctx, gh, issue(), "d-1", key)["action"] == "duplicate"
    assert len(tasks(gh_ctx)) == 1


def test_a_kept_webhook_event_without_write_access_is_dropped_as_today(gh_ctx):
    gh, key = FakeGh({"alice": "read"}), hook_secret(gh_ctx)
    assert post(gh_ctx, gh, issue(), "d-1", key)["action"] == "kept"
    assert asked(gh) == []
    out = intake.start_kept(gh_ctx, gh)
    assert out[0]["action"] == "dropped" and "write" in out[0]["why"]
    assert drops(gh_ctx) == [("the actor has no write access",)]
    assert tasks(gh_ctx) == []
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0


def test_a_webhook_is_kept_when_github_cannot_say_whether_the_actor_can_write(gh_ctx):
    from test_github_safety import PollGh

    g, key = PollGh({}, perm=ghclient.Resp(0, {}, {})), hook_secret(gh_ctx)
    assert post(gh_ctx, g, issue(), "d-1", key)["action"] == "kept"
    assert tasks(gh_ctx) == []
    g.perm = "write"
    assert intake.start_kept(gh_ctx, g)[0]["action"] == "task"


def test_a_fresh_webhook_event_is_tried_while_another_kept_event_waits(gh_ctx):
    gh, key = FakeGh({"alice": "write", "carol": "write"}), hook_secret(gh_ctx)
    intake.allow(gh_ctx.conn, "carol", "trigger")
    for i in range(1, 6):
        assert intake.handle(gh_ctx, gh, "issues", f"p{i}", numbered(i))["action"] == "task"
    assert intake.handle(gh_ctx, gh, "issues", "wait", numbered(6, actor="carol"))["action"] == "kept"
    gh_ctx.conn.execute("UPDATE github_kept SET next_at=?", (time.time() + 120,))
    gh_ctx.conn.execute("UPDATE tasks SET status='done'")
    assert post(gh_ctx, gh, numbered(7), "fresh", key)["action"] == "kept"
    out = intake.start_kept(gh_ctx, gh)
    assert [r["kept_event"] for r in out] == ["fresh"]
    assert gh_ctx.conn.execute("SELECT delivery_id FROM github_kept").fetchone()[0] == "wait"


def test_the_hook_route_answers_202_before_a_task_exists(gh_ctx, monkeypatch):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    monkeypatch.setattr(ghclient, "Gh", lambda *a, **k: FakeGh({"alice": "write"}))
    key = hook_secret(gh_ctx)
    c = TestClient(create_app(gh_ctx), base_url="http://127.0.0.1", client=("127.0.0.1", 50001))
    body = json.dumps(issue()).encode()
    hdr = {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "d-9", "content-type": "application/json",
           "X-Hub-Signature-256": sign(key, body)}
    r = c.post("/hooks/gh", content=body, headers=hdr)
    assert r.status_code == 202 and r.json()["action"] == "kept", r.text
    assert tasks(gh_ctx) == []
