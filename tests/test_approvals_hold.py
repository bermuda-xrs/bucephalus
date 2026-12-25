from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.context import AgentContext
from agent.control.server import create_app
from agent.execute.loop import run_task
from agent.github import merge, runner
from agent.kernel.asks import answers, ask, consume
from agent.kernel.tasks import create_task
from agent.kernel.types import Budget, Taint, TaskContract
from agent.models.base import PlanLimit
from agent.security.exposure import ToolNotExposed, ToolPolicy
from agent.security.origin import SCHEDULE, TELEGRAM
from conftest import make_config
from test_github_merge import FakeGh, gtask

FINAL = '<final>{"answer": "done"}</final>'
LONG = "line of text\n" * 384 + "THE-VERY-END"


def _write(content="hello", path="work/x.txt"):
    return '<action tool="write_file">' + json.dumps({"path": path, "content": content}) + "</action>"


def _task(ctx, origin="local"):
    return create_task(ctx.conn, ctx.log, TaskContract(goal="write a file", artifact_scope=["work"]),
                       Budget(usd=5.0, seconds=600), origin=origin)


@pytest.fixture
def asks(ctx, workspace):
    ctx.config.autonomy.auto_review = False
    ctx.config.autonomy.approve_scoped_writes = False
    return ctx


@pytest.fixture
def other(ctx, tmp_path):
    c = AgentContext(make_config(tmp_path))
    yield c
    c.close()


def _park(ctx, call, origin="local"):
    t = _task(ctx, origin)
    ctx.backends["cloud"].queue(call)
    r = run_task(ctx, t.id)
    assert r.status == "paused", r
    return t, r.approval_id


def at_once(*fns):
    start, out = threading.Barrier(len(fns)), [None] * len(fns)

    def go(n, fn):
        start.wait()
        try:
            out[n] = fn()
        except Exception as e:  # noqa: BLE001
            out[n] = e

    threads = [threading.Thread(target=go, args=a) for a in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def meeting(n=2, wait_s=1.5):
    # holds each caller until n of them are at this same line, so a race that exists is lost every time
    b = threading.Barrier(n)

    def meet(value=None):
        try:
            b.wait(wait_s)
        except threading.BrokenBarrierError:
            pass
        return value

    return meet


def _written(ctx):
    p = Path(ctx.config.root) / "work" / "x.txt"
    return p.read_text(encoding="utf-8") if p.exists() else None


def _outcomes(ctx, task_id):
    return [e["payload"]["outcome"] for e in ctx.log.events(task_id, "approval.consumed")]


def _notices(ctx):
    return " ".join(r[0] for r in ctx.conn.execute("SELECT detail_json FROM notifications"))


def test_the_console_shows_a_long_argument_whole(asks):
    _park(asks, _write(LONG))
    app = create_app(asks)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    assert LONG in c.get("/approvals").json()["pending"][0]["preview"]


def test_the_command_line_shows_a_long_argument_whole(asks):
    from rich.console import Console

    from agent.cli import cmd_approvals

    _park(asks, _write(LONG))
    out = io.StringIO()
    cmd_approvals(asks, argparse.Namespace(decide=None, yes=False), Console(file=out, width=200))
    assert LONG in out.getvalue()


def test_the_terminal_screen_shows_a_long_argument_whole(asks):
    from textual.widgets import TabbedContent

    from agent.tui.app import BucephalusTUI

    end = "x" * 600 + "THE-VERY-END"
    t, _ = _park(asks, _write(end))

    async def go():
        app = BucephalusTUI(asks)
        async with app.run_test(size=(100, 40)) as pilot:
            app.attach(t.id)
            app.query_one(TabbedContent).active = "approvals"
            await pilot.pause(0.5)
            log = app.query_one("#queue")
            return ["".join(seg.text for seg in line) for line in log.lines], log.size.width

    lines, width = asyncio.run(go())
    assert "THE-VERY-END" in "".join(lines).replace("\n", "")
    assert width and max(len(x.rstrip()) for x in lines) <= width, "a long line must wrap, not run off the screen"


def test_telegram_sends_a_long_argument_whole_and_the_buttons_last(asks):
    from agent.channel.telegram import FakeTransport, TelegramBot

    asks.config.channels.telegram.allowed_senders = ["7"]
    bot = TelegramBot(asks, FakeTransport())
    t = _task(asks, TELEGRAM)
    bot._bind(t.id, 7000)  # noqa: SLF001
    asks.backends["cloud"].queue(_write(LONG))
    bot.run(t.id)
    sent = bot.tx.sent
    assert LONG in "".join(m["text"].split("]\n", 1)[1] for m in sent)
    assert all(len(m["text"]) <= 4000 for m in sent)
    assert [bool(m["buttons"]) for m in sent] == [False] * (len(sent) - 1) + [True]
    assert [b["text"] for b in sent[-1]["buttons"][0]] == ["approve", "deny"]


def test_telegram_offers_no_approve_button_when_a_part_was_not_sent(asks):
    from agent.channel.telegram import FakeTransport, TelegramBot, TransportError

    class LosesTheSecond(FakeTransport):
        def send_message(self, chat_id, text, buttons=None):
            if text.startswith("[2 of"):
                raise TransportError("no connection")
            return super().send_message(chat_id, text, buttons=buttons)

    asks.config.limits.max_retries = 0
    bot = TelegramBot(asks, LosesTheSecond())
    t = _task(asks, TELEGRAM)
    bot._bind(t.id, 7000)  # noqa: SLF001
    asks.backends["cloud"].queue(_write("word " * 3000))
    bot.run(t.id)
    last = bot.tx.sent[-1]
    assert [b["text"] for b in last["buttons"][0]] == ["deny"] and "could not be sent" in last["text"], last


@pytest.mark.parametrize("kind", ["retry", "price", "approval", "budget", "schedule", "github.trouble", "telegram.trouble",
                                  "web.wait", "mcp.trouble", "skill.trouble"])
def test_every_kind_of_notice_can_be_read_on_the_command_line_and_in_the_console(ctx, kind):
    from types import SimpleNamespace

    from rich.console import Console

    from agent import retries
    from agent.schedule import cmd_notifications

    retries.notice(ctx, None, kind, {"text": "THE-NOTICE"})
    assert [r["text"] for r in retries.recent(ctx, 0)] == ["THE-NOTICE"]
    out = Console(record=True, width=200, file=open(os.devnull, "w"))  # noqa: SIM115
    cmd_notifications(ctx, SimpleNamespace(all=True, seen=False), out)
    assert "THE-NOTICE" in out.export_text()


def test_telegram_offers_no_approve_button_past_its_limit(asks):
    from agent.channel.telegram import FakeTransport, TelegramBot

    bot = TelegramBot(asks, FakeTransport())
    t = _task(asks, TELEGRAM)
    bot._bind(t.id, 7000)  # noqa: SLF001
    asks.backends["cloud"].queue(_write("word " * 6000))
    bot.run(t.id)
    [m] = bot.tx.sent
    assert [b["text"] for b in m["buttons"][0]] == ["deny"] and "bucephalus approvals" in m["text"]


def test_the_editor_link_shows_a_long_argument_whole(asks, workspace):
    pytest.importorskip("acp")
    from test_acp import Editor, _prompt, drive

    asks.backends["cloud"].queue(_write(LONG), FINAL)
    ed = Editor("reject_once")
    drive(asks, ed, lambda c: _prompt(c, workspace))
    call = ed.asked[0][0]
    shown = "".join(c.content.text for c in call.content or [])
    assert LONG in call.title + shown and len(call.title) <= 200


def test_a_short_action_is_still_shown_on_one_line(asks):
    t, _ = _park(asks, _write("hi"))
    assert asks.pending_approvals(t.id)[0]["preview"] == "write_file(content='hi', path='work/x.txt')"


def _review(ctx, args, transcript=""):
    from agent.plan.review import ReviewRequest, auto_review

    t = _task(ctx)
    return auto_review(ctx, ReviewRequest(task_id=t.id, tool="write_file", args=args, arg_taint=Taint.USER,
                                          compact_transcript=transcript), task=t)


def test_the_reviewer_reads_past_the_first_400_characters(ctx, workspace):
    ctx.backends["review"].queue("VERDICT: approve\nBECAUSE: rule 1")
    _review(ctx, {"path": "work/x.txt", "content": "a" * 3000 + "THE-VERY-END"})
    assert "THE-VERY-END" in ctx.backends["review"].prompts[-1]


def test_the_reviewer_is_told_when_the_evidence_was_cut(ctx, workspace):
    ctx.backends["review"].queue("VERDICT: approve\nBECAUSE: rule 1")
    _review(ctx, {"path": "work/x.txt", "content": "a"}, transcript="old\n" * 2000 + "newest")
    shown = ctx.backends["review"].prompts[-1]
    assert "newest" in shown and "earlier characters are not shown" in shown


def test_a_cut_line_of_evidence_says_so(ctx, task):
    ctx.log.append(task.id, "tool.receipt", {"tool": "x", "why": "b" * 500})
    ctx.log.append(task.id, "tool.receipt", {"tool": "y"})
    long, short = ctx.compact_transcript(task.id).splitlines()
    assert "cut" in long and "cut" not in short


@pytest.mark.parametrize("window", [200_000, 2_000], ids=["too-long-to-show", "too-long-for-its-window"])
def test_an_action_too_long_for_the_reviewer_goes_to_a_person(ctx, workspace, window):
    ctx.config.autonomy.approve_scoped_writes = False
    ctx.backends["review"].cfg.usable_context_window = window
    ctx.backends["review"].queue("VERDICT: approve\nBECAUSE: rule 1")
    content = "word " * (5000 if window > 100_000 else 2000)
    ctx.backends["cloud"].queue(_write(content), FINAL)
    t = _task(ctx)
    r = run_task(ctx, t.id)
    assert r.status == "paused" and _written(ctx) is None
    assert ctx.backends["review"].calls == []
    [a] = ctx.pending_approvals(t.id)
    assert content in a["preview"] and "too long" in a["reason"]


def test_only_one_of_two_decisions_on_one_approval_counts(asks, other, monkeypatch):
    from agent import context

    t, aid = _park(asks, _write())
    meet = meeting()
    monkeypatch.setattr(context, "local_user", lambda cfg: meet("someone"))
    got = at_once(lambda: asks.resolve_approval(aid, True), lambda: other.resolve_approval(aid, False))
    assert sorted(g["already_decided"] for g in got) == [False, True], got
    won = next(g for g in got if not g["already_decided"])
    late = next(g for g in got if g["already_decided"])
    status = asks.conn.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0]
    assert status == ("approved" if won["approved"] else "denied") == late["decision"]
    decided = [e for e in asks.log.events(t.id, "human.approved", "human.denied") if e["payload"].get("approval_id")]
    assert len(decided) == 1 and asks.log.verify(t.id)[0]


CHILD = """
import json, sys, time
from agent.config import Config
from agent.context import AgentContext
from agent.kernel.asks import answers, consume

ctx = AgentContext(Config.model_validate_json(open(sys.argv[1], encoding="utf-8").read()))
yes, ids = sys.argv[2] == "yes", json.loads(sys.argv[3])
print("ready", flush=True)
sys.stdin.readline()
won = [i for i in ids if not ctx.resolve_approval(i, yes)["already_decided"]]
print(json.dumps(won), flush=True)
sys.stdin.readline()
print(json.dumps([a.id for a in answers(ctx.conn) if consume(ctx.conn, a, "executed")]), flush=True)
"""


def test_two_processes_decide_and_use_each_approval_once(asks, tmp_path):
    t = _task(asks)
    ids = [ask(asks.conn, t.id, "write_file", {"n": n}, "p", "r") for n in range(25)]
    cfg = tmp_path / "config.json"
    cfg.write_text(asks.config.model_dump_json(), encoding="utf-8")
    src = str(Path(__file__).resolve().parents[1] / "src")
    code = f"import sys; sys.path.insert(0, {src!r})\n" + CHILD
    kids = [subprocess.Popen([sys.executable, "-c", code, str(cfg), way, json.dumps(ids)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True) for way in ("yes", "no")]
    try:
        for k in kids:
            assert k.stdout.readline().strip() == "ready"

        def both():
            for k in kids:
                k.stdin.write("go\n")
                k.stdin.flush()
            return [json.loads(k.stdout.readline()) for k in kids]

        yes, no = both()
        assert sorted(yes + no) == sorted(ids), "each approval has exactly one decision"
        status = dict(asks.conn.execute("SELECT id, status FROM approvals"))
        assert all(status[i] == "approved" for i in yes) and all(status[i] == "denied" for i in no)
        first, second = both()
        assert sorted(first + second) == sorted(ids), "each answer is used exactly once"
    finally:
        for k in kids:
            k.stdin.close()
            k.wait(30)
            k.stdout.close()
    assert len(asks.log.events(t.id, "approval.consumed")) == len(ids) and asks.log.verify(t.id)[0]


def test_the_command_line_says_when_a_decision_came_too_late(asks):
    from rich.console import Console

    from agent.cli import cmd_approvals

    _, aid = _park(asks, _write())
    asks.resolve_approval(aid, True)
    out = io.StringIO()
    cmd_approvals(asks, argparse.Namespace(decide=aid, yes=False), Console(file=out, width=200))
    assert "already approved" in out.getvalue()


def _approved_merge(ctx, gh):
    ctx.config.github.merge = "ask"
    t = gtask(ctx)
    aid = merge.after_checks(ctx, t.id, gh)["approval_id"]
    ctx.resolve_approval(aid, True)
    return t, aid


def test_two_runners_merge_an_approved_pull_request_once(ctx, other):
    gh, meet = FakeGh(), meeting()
    t, _ = _approved_merge(ctx, gh)
    real = gh.run

    def run(*args, stdin=None):
        if args[:2] == ("pr", "merge"):
            meet()
        return real(*args, stdin=stdin)

    gh.run = run
    at_once(lambda: runner.run_pending(ctx, gh), lambda: runner.run_pending(other, gh))
    assert len(gh.merged) == 1
    assert len(ctx.log.events(t.id, "pr.merged")) == 1 and _outcomes(ctx, t.id) == ["approved"]


def test_an_answer_is_used_up_only_once(asks, other):
    t, aid = _park(asks, _write())
    asks.resolve_approval(aid, True)
    [a], [b] = answers(asks.conn, t.id), answers(other.conn, t.id)
    used = at_once(lambda: consume(asks.conn, a, "executed"), lambda: consume(other.conn, b, "executed"))
    assert _outcomes(asks, t.id) == ["executed"] and sorted(used) == [False, True]


def _limited(b):
    b.cfg.kind = "claude_cli"

    def boom(prefix, tail):
        raise PlanLimit("5-hour limit reached")

    b._responder = boom  # noqa: SLF001


def _same_model_result(ctx):
    t = _task(ctx)
    r = run_task(ctx, t.id)
    assert r.status == "paused" and r.approval_id, r
    assert _written(ctx) is None, "the model approved its own action"
    [a] = ctx.pending_approvals(t.id)
    assert "same model" in a["reason"]
    return t


@pytest.fixture
def reviewed(ctx, workspace):
    ctx.config.autonomy.approve_scoped_writes = False
    ctx.backends["review"]._responder = lambda prefix, tail: (  # noqa: SLF001
        "VERDICT: approve\nBECAUSE: rule 1" if "permission reviewer" in prefix else _write())
    return ctx


def test_after_a_plan_limit_switch_a_model_does_not_review_itself(reviewed):
    _limited(reviewed.backends["cloud"])
    reviewed.config.cost.on_plan_limit = "auto:api:review"
    _same_model_result(reviewed)


def test_a_reviewer_that_is_switched_to_the_acting_model_does_not_decide(reviewed):
    reviewed.backends["cloud"].queue(_write(), "VERDICT: approve\nBECAUSE: rule 1")
    _limited(reviewed.backends["review"])
    reviewed.config.cost.on_plan_limit = "auto:api:cloud"
    _same_model_result(reviewed)


def test_one_model_under_two_backend_names_does_not_review_itself(reviewed):
    reviewed.backends["cloud"].cfg.model = reviewed.backends["review"].cfg.model
    reviewed.backends["cloud"].queue(_write())
    _same_model_result(reviewed)


def test_the_model_that_answered_counts_and_not_the_configured_name(reviewed):
    cloud, review = reviewed.backends["cloud"], reviewed.backends["review"]
    cloud.queue(_write())
    for b, name in ((cloud, "claude-opus-5"), (review, "anthropic/claude-opus-5-20260301")):
        real = b.complete
        b.complete = lambda real=real, name=name, **k: (r := real(**k), r.raw.update(model=name))[0]
    _same_model_result(reviewed)


def test_a_different_model_still_reviews(reviewed):
    reviewed.backends["cloud"].queue(_write(), FINAL)
    t = _task(reviewed)
    assert run_task(reviewed, t.id).status == "done" and _written(reviewed) == "hello"


def test_a_preset_with_one_model_in_both_roles_is_saved_only_after_a_warning(ctx, workspace, monkeypatch):
    app = create_app(ctx)
    c = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + app.state.token})
    both = {"executor_model": "granite4.1:8b", "reviewer_model": "granite4.1:8b"}
    r = c.put("/presets/same", json=both)
    assert r.status_code == 409 and "same model" in r.json()["detail"]
    assert c.get("/presets").json()["presets"] == []
    r = c.put("/presets/same", json={**both, "accept_same_model": True})
    assert r.status_code == 200 and "accept_same_model" not in r.json()["body"]
    half = {"executor_model": ctx.backends["review"].cfg.model}
    assert c.put("/presets/half", json=half).status_code == 409, "the other role keeps the model it has now"


def _tamper(ctx, aid, **cols):
    for k, v in cols.items():
        ctx.conn.execute(f"UPDATE approvals SET {k}=? WHERE id=?", (v, aid))
    ctx.conn.commit()


@pytest.mark.parametrize("cols", [
    {"args_json": json.dumps({"path": "work/x.txt", "content": "not what was shown"})},
    {"tool": "append_to_outbox", "args_json": json.dumps({"to": "x@example.test", "body": "b"})},
], ids=["other-arguments", "other-tool"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_an_action_changed_in_the_database_is_not_run(asks, cols, when):
    t, aid = _park(asks, _write())
    if when == "before":
        _tamper(asks, aid, **cols)
    asks.resolve_approval(aid, True)
    if when == "after":
        _tamper(asks, aid, **cols)
    asks.backends["cloud"].queue(FINAL)
    run_task(asks, t.id)
    assert _written(asks) is None and not (Path(asks.config.root) / "runs" / "outbox.log").exists()
    assert _outcomes(asks, t.id) == ["void"]
    assert "changed after it was asked for" in asks.backends["cloud"].prompts[-1]
    assert "changed after it was asked for" in _notices(asks), "a person is told"


def test_an_approval_nobody_gave_is_not_run(asks):
    t, aid = _park(asks, _write())
    _tamper(asks, aid, status="approved")
    asks.backends["cloud"].queue(FINAL)
    run_task(asks, t.id)
    assert _written(asks) is None and _outcomes(asks, t.id) == ["void"]


def test_an_approval_from_before_the_record_was_kept_is_asked_for_again(asks):
    t = _task(asks)
    asks.conn.execute("INSERT INTO approvals(id, task_id, step_id, tool, args_json, preview, reason, status, created_at) "
                      "VALUES ('a_old',?,'0','write_file',?,'write_file(...)','r','pending',1)",
                      (t.id, json.dumps({"path": "work/x.txt", "content": "hello"})))
    asks.conn.commit()
    asks.resolve_approval("a_old", True)
    asks.backends["cloud"].queue(_write())
    r = run_task(asks, t.id)
    assert _written(asks) is None and _outcomes(asks, t.id) == ["void"]
    assert "older version" in asks.backends["cloud"].prompts[-1] and "older version" in _notices(asks)
    assert r.status == "paused" and r.approval_id != "a_old"
    asks.resolve_approval(r.approval_id, True)
    asks.backends["cloud"].queue(FINAL)
    run_task(asks, t.id)
    assert _written(asks) == "hello"


def test_a_changed_merge_is_not_done_and_is_asked_for_again_from_the_record(ctx):
    gh = FakeGh()
    t, aid = _approved_merge(ctx, gh)
    _tamper(ctx, aid, args_json=json.dumps({"url": "https://github.example/o/r/pull/9", "head": "a" * 40}))
    out = runner.run_pending(ctx, gh)[-1]
    assert gh.merged == [] and _outcomes(ctx, t.id) == ["void"]
    [again] = ctx.pending_approvals(t.id)
    assert again["id"] == out["approval_id"]
    ctx.resolve_approval(again["id"], True)
    assert runner.run_pending(ctx, gh)[-1]["merged"].endswith("/pull/8")


def test_limiting_a_scheduled_task_further_keeps_its_ban_on_mcp_tools(ctx):
    t = _task(ctx, SCHEDULE)
    assert ctx.tool_policy(t.id).denies("mcp__mail__send")
    ctx.restrict_tools(t.id, ToolPolicy(frozenset({"run_code"}), "no code"))
    policy = ctx.tool_policy(t.id)
    assert policy.denies("mcp__mail__send") and policy.denies("run_code") and policy.denies("git_push")


def test_a_ban_on_a_family_of_tools_cannot_be_lifted(ctx, task):
    ctx.restrict_tools(task.id, ToolPolicy(frozenset(), "no servers", ("mcp__",)))
    with pytest.raises(ToolNotExposed, match="mcp__"):
        ctx.restrict_tools(task.id, ToolPolicy(frozenset({"run_code"}), "no code"))


def _denied(tail):
    return tail.count("A human DENIED write_file")


def test_a_refusal_reaches_the_model_after_a_crash_and_only_once(asks):
    t, aid = _park(asks, _write())
    asks.resolve_approval(aid, False)
    cloud, real = asks.backends["cloud"], asks.backends["cloud"].complete

    def die(**k):
        raise RuntimeError("the server went away")

    for _ in range(2):
        cloud.complete = die
        assert run_task(asks, t.id).status == "crashed"
    cloud.complete = real
    cloud.queue(_write("another"))
    assert run_task(asks, t.id).status == "paused"
    assert _denied(cloud.calls[-1]["tail"]) == 1
    assert "hello" in cloud.calls[-1]["tail"]


def test_a_refusal_is_shown_once_when_nothing_crashed(asks):
    t, aid = _park(asks, _write())
    asks.resolve_approval(aid, False)
    cloud = asks.backends["cloud"]
    cloud.queue(_write("another"))
    r = run_task(asks, t.id)
    assert r.status == "paused" and _denied(cloud.calls[-1]["tail"]) == 1
    asks.resolve_approval(r.approval_id, False)
    cloud.queue(FINAL)
    assert run_task(asks, t.id).status == "done"
    assert _denied(cloud.calls[-1]["tail"]) == 2, "two refusals, each shown once"
