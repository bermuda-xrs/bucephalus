# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
from rich.console import Console

from agent.control import webhooks
from agent.github import cli as ghcli, client as ghclient, intake, runner
from agent.github.client import GitHubUnreachable, Resp
from test_github_intake import FakeGh, gh_ctx, issue, sign, tasks  # noqa: F401
from test_github_safety import PollGh, assigned, trouble  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def command(ctx, action, name=""):
    console = Console(record=True, width=400)
    code = ghcli.cmd_github(ctx, SimpleNamespace(action=action, name=name, list=None), console)
    return code, console.export_text()


def hook_client(ctx):
    from fastapi.testclient import TestClient

    from agent.control.server import create_app

    return TestClient(create_app(ctx), base_url="http://127.0.0.1", client=("127.0.0.1", 50001))


def test_an_enabled_github_hook_accepts_a_body_over_64kb(gh_ctx, monkeypatch):
    monkeypatch.setattr(ghclient, "Gh", lambda *a, **k: FakeGh({"alice": "write"}))
    out = webhooks.create(gh_ctx, "gh", "github events", "work", kind="github")
    plain = webhooks.create(gh_ctx, "notes", "plain notes", "work")
    c = hook_client(gh_ctx)
    body = json.dumps({**issue(), "pad": "x" * 70_000}).encode()
    assert webhooks.MAX_BODY < len(body) < webhooks.MAX_GITHUB_BODY
    hdr = {"X-GitHub-Event": "issues", "X-GitHub-Delivery": "d-big", "content-type": "application/json",
           "X-Hub-Signature-256": sign(out["secret"], body)}
    r = c.post("/hooks/gh", content=body, headers=hdr)
    assert r.status_code == 202, r.text
    assert c.post("/hooks/nosuch", content=body, headers=hdr).status_code == 401
    webhooks.set_enabled(gh_ctx, "gh", False)
    assert c.post("/hooks/gh", content=body, headers=hdr).status_code == 401
    r = c.post("/hooks/notes", content=body, headers={"X-Hook-Secret": plain["secret"], "X-Delivery-Id": "p1"})
    assert r.status_code == 413 and "64 KB" in r.text


def test_a_github_hook_over_10mb_is_refused_and_the_message_names_the_limit(gh_ctx):
    webhooks.create(gh_ctx, "gh", "github events", "work", kind="github")
    c = hook_client(gh_ctx)
    r = c.post("/hooks/gh", content=b"x" * (webhooks.MAX_GITHUB_BODY + 1),
               headers={"X-GitHub-Event": "issues", "X-GitHub-Delivery": "d", "content-type": "application/json"})
    assert r.status_code == 413 and "10 MB" in r.text
    assert c.post("/hooks/nosuch", content=b"x" * 70_000,
                  headers={"X-GitHub-Event": "issues", "X-GitHub-Delivery": "d"}).status_code == 401


def test_an_event_that_its_task_could_not_keep_as_a_file_is_refused_at_once(gh_ctx):
    out = webhooks.create(gh_ctx, "gh", "github events", "work", kind="github")
    body = json.dumps({**issue(), "pad": [0] * 3_000_000}, separators=(",", ":")).encode()
    assert len(body) < webhooks.MAX_GITHUB_BODY
    hdr = {"x-github-event": "issues", "x-github-delivery": "d-wide", "x-hub-signature-256": sign(out["secret"], body)}
    with pytest.raises(webhooks.Refused) as e:
        webhooks.receive_github(gh_ctx, "gh", hdr, body, FakeGh({"alice": "write"}))
    assert e.value.status == 413 and "10 MB" in str(e.value)
    assert gh_ctx.conn.execute("SELECT COUNT(*) FROM github_kept").fetchone()[0] == 0


def test_github_hook_prints_the_events_to_tick_and_that_json_is_required(gh_ctx):
    code, text = command(gh_ctx, "hook", "gh")
    assert code == 0
    assert "application/json" in text and "not read" in text
    for name in intake.HOOK_EVENTS:
        assert name in text, name
    assert "secret:" in text and "/hooks/gh" in text


@pytest.mark.parametrize("msg, mark", [
    ("You have exceeded a secondary rate limit. Please wait a few minutes", "secondary rate limit"),
    ("Resource not accessible by integration", "Resource not accessible by integration"),
])
def test_a_special_403_is_retried_and_never_counts_as_write_access(gh_ctx, msg, mark):
    perm = Resp(403, {}, {"message": msg, "permission": "admin"})
    with pytest.raises(GitHubUnreachable, match=mark):
        intake.has_write(PollGh({}, perm=perm), "o/r", "alice")
    assert intake.has_write(PollGh({}, perm=Resp(403, {}, {"message": "nope", "permission": "admin"})),
                            "o/r", "alice") is False
    g = PollGh({"o/r": [[assigned(1)]]}, perm=perm)
    p = runner.Poller(gh_ctx, g)
    p.once()
    assert tasks(gh_ctx) == [] and any(mark in t for t in trouble(gh_ctx))
    g.perm = "write"
    p.waits.ok("ev-1")
    p.once()
    assert len(tasks(gh_ctx)) == 1


def test_the_poll_loop_prints_the_repos_and_each_notice(gh_ctx):
    said = []
    g = PollGh({"o/r": OSError("token was refused")})
    p = runner.Poller(gh_ctx, g, say=said.append)
    p.once()
    p.once()
    assert len(said) == 1 and "token was refused" in said[0] and "is not read" in said[0]
    with pytest.raises(KeyboardInterrupt):
        p.run(lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    start = next(s for s in said if "stop" in s.lower())
    assert "o/r" in start


def test_github_poll_prints_through_the_console(gh_ctx, monkeypatch):
    class P:
        def __init__(self, ctx, client, say=None):
            self.ctx, self.say = ctx, say

        def run(self):
            if self.say:
                self.say(f"polling {', '.join(intake.listed(self.ctx.conn, 'repo'))}; Ctrl+C to stop")

    monkeypatch.setattr(ghcli, "Poller", P)
    monkeypatch.setattr(ghcli, "Gh", lambda **k: object())
    code, text = command(gh_ctx, "poll")
    assert code == 0 and "o/r" in text and "stop" in text.lower()
