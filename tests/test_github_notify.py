# ruff: noqa: F811
from __future__ import annotations

import shutil

import pytest
from rich.console import Console

from agent import cli
from agent import schedule as sched
from agent.github import intake, notify
from agent.channel.telegram import FakeTransport
from test_github_intake import FakeGh, comment, gh_ctx, issue, tasks  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def notes(ctx, kind="github"):
    return [n for n in sched.notifications(ctx.conn, unseen_only=False) if n["kind"] == kind]


def test_a_non_trigger_actors_event_notifies_and_starts_no_task(gh_ctx):
    out = intake.handle(gh_ctx, FakeGh(), "issue_comment", "d1", comment("@bucephalus-bot please", actor="mallory"))
    assert out["action"] == "notified" and not tasks(gh_ctx)
    d = notes(gh_ctx)[0]["detail"]
    assert d["repo"] == "o/r" and d["event"] == "mention" and d["login"] == "mallory"
    assert d["title"] == "Fix the parser" and d["url"] == "https://github.com/o/r/issues/5#c1"


def test_strangers_off_silences_strangers_only(gh_ctx):
    gh_ctx.config.github.notify.strangers = False
    intake.allow(gh_ctx.conn, "bob", "merge")
    assert intake.handle(gh_ctx, FakeGh(), "issues", "d1", issue(action="opened", actor="mallory"))["action"] == "dropped"
    assert intake.handle(gh_ctx, FakeGh(), "issues", "d2", issue(action="opened", actor="bob"))["action"] == "notified"
    assert [n["detail"]["login"] for n in notes(gh_ctx)] == ["bob"]


def test_a_duplicate_id_notifies_once(gh_ctx):
    for _ in range(3):
        intake.handle(gh_ctx, FakeGh(), "issues", "same", issue(action="opened", actor="mallory"))
    assert len(notes(gh_ctx)) == 1


def test_the_hourly_cap_produces_one_summary(gh_ctx, monkeypatch):
    t0 = 1_800_000_000.0 - (1_800_000_000.0 % 3600) + 10
    monkeypatch.setattr(notify.time, "time", lambda: t0)
    for i in range(25):
        intake.handle(gh_ctx, FakeGh(), "issues", f"d{i}", issue(action="opened", actor="mallory"))
    monkeypatch.setattr(sched.time, "time", lambda: t0)
    assert len(notes(gh_ctx)) == notify.PER_HOUR == 20
    assert not notes(gh_ctx, "github.more"), "the summary waits for the end of the hour"
    monkeypatch.setattr(sched.time, "time", lambda: t0 + 3600)
    more = notes(gh_ctx, "github.more")
    assert len(more) == 1 and more[0]["detail"]["more"] == 5 and more[0]["detail"]["repo"] == "o/r"
    assert more[0]["created_at"] <= t0, "the summary is stored at the real time, never in the future"


def test_a_notification_reaches_the_allowed_senders_over_telegram(gh_ctx, monkeypatch):
    from agent.channel import telegram

    tx, tokens = FakeTransport(), []
    monkeypatch.setattr(telegram, "HttpTransport", lambda token: tokens.append(token) or tx)
    monkeypatch.setenv(gh_ctx.config.channels.telegram.token_env, "t0ken")
    gh_ctx.config.channels.telegram.enabled = True
    gh_ctx.config.channels.telegram.allowed_senders = ["42", "43"]
    intake.handle(gh_ctx, FakeGh(), "issues", "d1", issue(action="opened", actor="mallory"))
    assert tokens == ["t0ken"] and [m["chat_id"] for m in tx.sent] == ["42", "43"]
    assert tx.sent[0]["text"].startswith("o/r ") and "mallory" in tx.sent[0]["text"]
    gh_ctx.config.channels.telegram.enabled = False
    intake.handle(gh_ctx, FakeGh(), "issues", "d2", issue(action="opened", actor="mallory"))
    assert len(tx.sent) == 2, "a disabled channel sends nothing"


def test_the_text_is_truncated_plain_and_never_reaches_a_model(gh_ctx, monkeypatch):
    import agent.execute.loop as loop

    monkeypatch.setattr(loop, "run_task", lambda *a, **k: pytest.fail("a notification ran a model"))
    from agent.channel import telegram

    tx = FakeTransport()
    monkeypatch.setattr(telegram, "HttpTransport", lambda token: tx)
    monkeypatch.setenv(gh_ctx.config.channels.telegram.token_env, "t0ken")
    gh_ctx.config.channels.telegram.enabled = True
    gh_ctx.config.channels.telegram.allowed_senders = ["42"]
    body = "**bold** [red]x[/red] \x1b[31m\u202e" + "y" * 400
    intake.handle(gh_ctx, FakeGh(), "issue_comment", "d1", comment(body, actor="mallory"))
    d = notes(gh_ctx)[0]["detail"]
    assert len(d["text"]) <= 200 and "\x1b" not in d["text"] and "\u202e" not in d["text"]
    assert d["text"].startswith("**bold** [red]x[/red]") and "@" not in d["login"]
    assert not gh_ctx.conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    assert len(tx.sent) == 1 and tx.sent[0]["chat_id"] == "42" and "**bold**" in tx.sent[0]["text"]
    con = Console(record=True, width=400)
    args = cli.build_parser().parse_args(["notifications", "--all"])
    args.fn(gh_ctx, args, con)
    assert "[red]x[/red]" in con.export_text(), "notification text is printed as text, never as markup"


def test_the_users_own_events_are_skipped(gh_ctx):
    intake.deny(gh_ctx.conn, "owner", "trigger")
    for i, who in enumerate(("owner", "bucephalus-bot")):
        out = intake.handle(gh_ctx, FakeGh(), "issues", f"d{i}", issue(action="opened", actor=who))
        assert out["action"] == "dropped" and "own" in out["why"]
    assert not notes(gh_ctx)
