from __future__ import annotations

import argparse
import io

import pytest
from rich.console import Console

from agent.channel.telegram import FakeTransport, TelegramBot
from agent.cli import cmd_approvals
from agent.execute.loop import run_task
from agent.kernel.asks import to_resume
from agent.kernel.tasks import create_task, set_status
from agent.kernel.types import Budget, TaskContract, TaskStatus
from agent.security.origin import GITHUB, TELEGRAM


def _paused(ctx, origin="local"):
    ctx.config.autonomy.auto_review = False
    t = create_task(ctx.conn, ctx.log, TaskContract(goal="write a file", artifact_scope=["work"]),
                    Budget(usd=5.0, seconds=600), origin=origin)
    aid = ctx.request_approval(t, ctx.tools.get("write_file"), {"path": "work/x.txt", "content": "hello"}, "why", 0)
    set_status(ctx.conn, ctx.log, t, TaskStatus.PAUSED, "approval required for write_file")
    return t, aid


def _decide(ctx, aid, yes):
    out = io.StringIO()
    code = cmd_approvals(ctx, argparse.Namespace(decide=aid, yes=yes), Console(file=out, width=200))
    return code, out.getvalue()


def test_an_approval_of_a_paused_task_says_to_run_it(ctx):
    t, aid = _paused(ctx)
    code, out = _decide(ctx, aid, True)
    assert code == 0
    assert f"{aid} → approved" in out
    assert f"next: bucephalus run {t.id}" in out
    code, again = _decide(ctx, aid, True)
    assert code == 0 and "already approved" in again
    assert "next: bucephalus run" not in again


def test_a_denial_of_a_paused_task_says_the_same_run_command(ctx):
    t, aid = _paused(ctx)
    code, out = _decide(ctx, aid, False)
    assert code == 0
    assert f"{aid} → denied" in out
    assert f"next: bucephalus run {t.id}" in out


@pytest.mark.parametrize("origin", ["local", TELEGRAM, GITHUB])
def test_a_board_item_continues_its_board(ctx, task, origin):
    from test_r1_board_lease import _board

    ctx.config.autonomy.auto_review = False
    _board(ctx, task, 1)
    ctx.config.autonomy.plan_required = True
    ctx.backends["cloud"].queue('<action tool="write_file">{"path": "work/1/a.txt", "content": "x"}</action>')
    r = run_task(ctx, task.id)
    assert r.status == "paused" and r.approval_id, r
    child = ctx.pending_approvals()[0]["task_id"]
    ctx.conn.execute("UPDATE tasks SET origin=?", (origin,))
    ctx._origin.clear()
    assert child != task.id
    code, out = _decide(ctx, r.approval_id, True)
    assert code == 0
    assert child not in out
    if origin == "local":
        assert f"next: bucephalus run {task.id}" in out
    else:
        assert to_resume(ctx.conn, origin) == [task.id] and "takes it up" in out
    if origin == TELEGRAM:
        assert TelegramBot(ctx, FakeTransport())._due(task.id)


@pytest.mark.parametrize("origin, program", [
    (TELEGRAM, "bucephalus channel"),
    (GITHUB, "bucephalus github poll"),
])
def test_a_channel_task_says_which_program_takes_it_up(ctx, origin, program):
    t, aid = _paused(ctx, origin=origin)
    code, out = _decide(ctx, aid, True)
    assert code == 0
    assert f"{aid} → approved" in out
    assert f"{program} takes it up" in out
    assert f"bucephalus run {t.id}" not in out
