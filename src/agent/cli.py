from __future__ import annotations

import argparse
import json
import sys

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import evals, schedule, siwc
from .assure import cli as assure_cli
from .assure.cli import cmd_alerts
from .channel import cli as channel_cli
from .context import AgentContext
from .control import cli as control_cli
from .control.cli import cmd_serve
from .execute import cli as execute_cli
from .execute.loop import is_done, run_task
from .github import cli as github_cli
from .github.intake import NEEDS_GIT_MODE
from .instrument import cli as instrument_cli
from .kernel import cli as kernel_cli
from .kernel.tasks import create_task, load_task
from .kernel.types import Budget, TaskContract
from .memory import cli as memory_cli
from .plan.planner import approve_plan, draft_plan, load_plan, reject_plan
from .security.origin import GITHUB, TELEGRAM
from .shown import short, visible
from .skills import cli as skills_cli
from .skills.cli import _parse_drafted_from
from .tui import cli as tui_cli
from .tui.theme import PlainConsole, banner, load_theme
from .who import who

__all__ = ["_parse_drafted_from", "cmd_alerts", "cmd_serve"]


def cmd_new(ctx, args, console) -> int:
    contract = TaskContract(
        goal=args.goal,
        success_criterion=args.criterion,
        artifact_scope=args.scope or [],
    )
    budget = Budget(
        usd=ctx.config.limits.default_task_budget_usd if args.usd is None else args.usd,
        seconds=args.seconds or ctx.config.limits.default_task_budget_seconds,
    )
    task = create_task(ctx.conn, ctx.log, contract, budget)
    console.print(f"task {task.id} created")
    if not contract.artifact_scope:
        console.print("no --scope: this task may read or write no file "
                      "(an empty scope permits nothing). Pass --scope work to "
                      "declare one.", style="yellow")
    console.print(f"next: bucephalus plan {task.id}")
    return 0


def cmd_plan(ctx, args, console) -> int:
    task = load_task(ctx.conn, args.task_id)
    theme = load_theme(ctx)
    plan = draft_plan(ctx, task, board=getattr(args, "board", False))
    console.print(
        Panel(
            plan.render(),
            title="plan — human touch #1",
            border_style=theme["accent"],
        )
    )
    if plan.open_questions:
        console.print(
            "answer the open questions before approving; that is what keeps this to two touches.",
            style=theme["warning"],
        )
    console.print(f"approve: bucephalus approve {task.id} {plan.id}")
    return 0


def cmd_approve(ctx, args, console) -> int:
    task = load_task(ctx.conn, args.task_id)
    plan = load_plan(ctx, task.id)
    if plan is None:
        console.print("no plan drafted for this task", style="red")
        return 1
    if args.plan_id and args.plan_id != plan.id:
        console.print(
            f"plan hash mismatch: you approved {args.plan_id[:12]}, "
            f"current draft is {plan.id[:12]}", style="red"
        )
        return 1
    try:
        approve_plan(ctx, task, plan)
    except ValueError as e:
        console.print(str(e), style="red", markup=False)
        return 1
    console.print(f"plan {plan.id[:12]} approved and pinned")
    return 0


def cmd_reject(ctx, args, console) -> int:
    task = load_task(ctx.conn, args.task_id)
    plan = load_plan(ctx, task.id)
    if plan is None:
        console.print("no plan to reject", style="red")
        return 1
    try:
        reject_plan(ctx, task, plan, args.comment or "")
    except ValueError as e:
        console.print(str(e), style="red", markup=False)
        return 1
    console.print("plan rejected; redraft with bucephalus plan")
    return 0


def cmd_run(ctx, args, console) -> int:
    theme = load_theme(ctx)
    task = load_task(ctx.conn, args.task_id)
    if task.origin == GITHUB and not ctx.config.git_mode:
        console.print(f"refused: {NEEDS_GIT_MODE}", style="red", markup=False)
        return 1
    if ctx.config.autonomy.plan_required and ctx.approved_plan(task) is None:
        console.print("plan_required is on: approve a plan first", style="red")
        return 1

    from .stream import subscribe

    unsubscribe = subscribe(args.task_id, lambda kind, d: kind == "notice" and console.print(d["text"], style=theme["warning"], markup=False))
    try:
        with console.status("working...", spinner="dots"):
            result = run_task(ctx, args.task_id)
    finally:
        unsubscribe()
    if result.status == "retry_limit":
        return 2
    if result.status == "already_done":
        console.print(result.reason, style=theme["warning"], markup=False)
        return 2
    for e in ctx.log.events(args.task_id, "model.window_short"):
        console.print(e["payload"]["warning"], style="yellow")

    if result.status == "paused":
        console.print(
            Panel(
                f"{result.reason}\napproval id: {result.approval_id}\nread it whole: bucephalus approvals\n"
                f"decide with: bucephalus approvals --decide {result.approval_id} --yes (or --no)",
                title="parked for you",
                border_style=theme["warning"],
            )
        )
        return 0

    style = theme["success"] if is_done(result.status) else theme["warning"]
    answer = result.answer if isinstance(result.answer, str) else json.dumps(result.answer, indent=2)
    console.print(
        Panel(
            f"{answer}",
            title=f"result — human touch #2 ({result.status}, {result.steps} steps)",
            border_style=style,
        )
    )
    _print_budget(ctx, console, args.task_id, theme)
    _offer_pr(ctx, console, args.task_id)
    return 0 if is_done(result.status) else 2


def _fmt(value, spec: str) -> str:
    return "n/a" if value is None else format(value, spec)


def _print_budget(ctx, console, task_id, theme) -> None:
    m = ctx.telemetry.metrics(task_id)
    console.print(
        f"paid {m.paid_tokens:,} tok · free {m.free_tokens:,} tok · "
        f"${_fmt(m.cost_usd, '.4f')} · cache hit {_fmt(m.cache_hit_ratio, '.0%')} · "
        f"{m.wall_ms/1000:.1f}s", style=theme["muted"]
    )
    alarm = ctx.telemetry.cache_alarm(task_id)
    if alarm:
        console.print(f"cache alarm: {alarm}", style=theme["warning"])


def _offer_pr(ctx, console, task_id: str) -> None:
    from .github.pr import pr_state

    if pr_state(ctx.conn, task_id).offerable:
        console.print(f"open a draft PR: bucephalus pr {task_id}")


def cmd_status(ctx, args, console) -> int:
    theme = load_theme(ctx)
    t = Table(title="tasks")
    for c in ("task", "status", "goal", "cost", "steps", "requested by"):
        t.add_column(c)
    rows = ctx.conn.execute(
        "SELECT id, status FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT 20"
    ).fetchall()
    for tid, status in rows:
        task = load_task(ctx.conn, tid)
        m = ctx.telemetry.metrics(tid)
        t.add_row(tid[:14], status, short(task.contract.goal, 48), f"${m.cost_usd:.4f}", str(m.n_calls),
                  who(ctx, task)["requested_by"])
    console.print(t)
    for name, b in ctx.backends.items():
        if st := b.login():
            if st["logged_in"]:
                console.print(f"{name}: signed in to {b.account} ({st['plan'] or 'plan unknown'})")
            else:
                console.print(f"{name}: not signed in to {b.account} - run `{b.login_command}`", style=theme["warning"])
    pend = ctx.pending_approvals()
    if pend:
        console.print(f"{len(pend)} approval(s) waiting — bucephalus approvals", style=theme["warning"])
    return 0


def _say_next(ctx, console, out: dict) -> None:
    from .control.server.shared import to_run
    from .execute.loop import not_started
    from .kernel.asks import owner, to_resume

    tid = to_run(ctx, out["task_id"])
    task = load_task(ctx.conn, tid)
    if task.status != "paused":
        return
    origin = ctx.task_origin(out["task_id"])
    if origin in (TELEGRAM, GITHUB) and owner(ctx.conn, out["task_id"]) in to_resume(ctx.conn, origin):
        console.print(("bucephalus channel" if origin == TELEGRAM else "bucephalus github poll") + " takes it up")
        return
    if not out["approved"] and not_started(ctx, task) is not None:
        return
    console.print(f"next: bucephalus run {tid}")


def cmd_approvals(ctx, args, console) -> int:
    theme = load_theme(ctx)
    if args.decide and args.yes is None:
        console.print(f"nothing was decided: add --yes to approve or --no to deny {args.decide}", style="red")
        return 2
    if args.decide:
        out = ctx.resolve_approval(args.decide, approve=args.yes)
        said = f"already {out['decision']}; your answer was not used" if out["already_decided"] else \
            "approved" if out["approved"] else "denied"
        console.print(f"{args.decide} → {said}")
        if not out["already_decided"]:
            _say_next(ctx, console, out)
        return 0
    pend = ctx.pending_approvals()
    if not pend:
        console.print("nothing waiting")
        return 0
    t = Table(title="pending approvals", border_style=theme["warning"])
    for c in ("id", "task", "tool", "preview", "why"):
        t.add_column(c, overflow="fold")
    for a in pend:
        a.update({k: visible(a[k]) for k in ("tool", "preview", "reason")})  # hidden characters must be seen to be judged
        t.add_row(a["id"], a["task_id"][:12], a["tool"], short(a["preview"], 60), short(a["reason"], 40))
    console.print(t)
    for a in pend:
        if len(a["preview"]) > 60 or len(a["reason"]) > 40:  # the table cut it
            console.print(f"\n{a['id']}  {a['preview']}\nwhy: {a['reason']}", markup=False, highlight=False, soft_wrap=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bucephalus", description="Bucephalus")
    from .paths import default_config_path

    p.add_argument("--config",
                   default=str(default_config_path() or "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="create a task")
    n.add_argument("goal")
    n.add_argument("--criterion", default="always_pass")
    n.add_argument("--scope", nargs="*")
    n.add_argument("--usd", type=float)
    n.add_argument("--seconds", type=int)
    n.set_defaults(fn=cmd_new)

    pl = sub.add_parser("plan", help="draft a plan (read-only)")
    pl.add_argument("task_id")
    pl.add_argument("--board", action="store_true", help="a long task: write a run board (spec, items, progress)")
    pl.set_defaults(fn=cmd_plan)

    ap = sub.add_parser("approve", help="approve and pin a plan")
    ap.add_argument("task_id")
    ap.add_argument("plan_id", nargs="?")
    ap.set_defaults(fn=cmd_approve)

    rj = sub.add_parser("reject", help="reject a plan with a comment")
    rj.add_argument("task_id")
    rj.add_argument("--comment")
    rj.set_defaults(fn=cmd_reject)

    r = sub.add_parser("run", help="execute an approved plan")
    r.add_argument("task_id")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("status", help="list tasks")
    s.set_defaults(fn=cmd_status)

    a = sub.add_parser("approvals", help="list or decide pending approvals")
    a.add_argument("--decide", metavar="ID", help="needs --yes or --no")
    answer = a.add_mutually_exclusive_group()
    answer.add_argument("--yes", action="store_true", default=None, help="with --decide: approve")
    answer.add_argument("--no", dest="yes", action="store_false", default=None, help="with --decide: deny")
    a.set_defaults(fn=cmd_approvals)

    for register in (assure_cli.register, control_cli.register, tui_cli.register, memory_cli.register,
                     kernel_cli.register, instrument_cli.register, skills_cli.register, execute_cli.register,
                     schedule.register, channel_cli.register, evals.register, siwc.register, github_cli.register):
        register(sub)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    console = PlainConsole()
    ctx = None
    try:
        ctx = AgentContext.open(args.config)
        if args.cmd in ("status", "new"):
            banner(ctx, console)
        return args.fn(ctx, args, console)
    except Exception as e:  # noqa: BLE001
        console.print(Text.assemble((type(e).__name__, "bold red"), f": {e}"))
        return 1
    finally:
        if ctx is not None:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
