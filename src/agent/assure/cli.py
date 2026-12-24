from __future__ import annotations

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..kernel.integrity import verify_all
from ..tui.theme import load_theme
from .monitor import flags as monitor_flags


def cmd_alerts(ctx, args, console) -> int:
    from ..channel.telegram import recent_drops

    theme = load_theme(ctx)
    findings = verify_all(ctx.conn, ctx.log, ctx.anchor, ctx.memory)
    for f in findings:
        if f.get("severity") != "critical":
            console.print(f"integrity note: {f['task_id'][:12]}: {f['detail']}")
    findings = [f for f in findings if f.get("severity") == "critical"]
    if findings:
        body ="\n".join(f"{f['task_id'][:12]}: {f['detail']}" for f in findings)
        console.print(
            Panel(
                Text(body, style="bold"),
                title="!! INTEGRITY — CHAIN OR ANCHOR MISMATCH !!",
                border_style=theme["danger"],
            )
        )
    else:
        console.print("integrity: all chains verify against the anchor")

    flags = monitor_flags(ctx.conn)
    if flags:
        t = Table(title="monitor findings (not shown to the agent)")
        for c in ("task", "severity", "finding"):
            t.add_column(c, overflow="fold")
        for f in flags[:20]:
            t.add_row(f["task_id"][:12], f["severity"], f["finding"])
        console.print(t)
        if len(flags) > 20:
            console.print(f"{len(flags) - 20} more")

    drops = recent_drops(ctx.conn, limit=10)
    if drops:
        t = Table(title="dropped channel messages (no task was created)")
        for c in ("channel", "sender", "reason", "bytes"):
            t.add_column(c, overflow="fold")
        for d in drops:
            t.add_row(d["channel"], d["sender"], d["reason"], str(d["body_len"]))
        console.print(t)
    return 1 if findings else 0


def cmd_verify(ctx, args, console) -> int:
    return cmd_alerts(ctx, args, console)


def cmd_monitor(ctx, args, console) -> int:
    from .monitor import UNKNOWN, run_monitor

    n = run_monitor(ctx, args.task_id)
    unread = [f for f in monitor_flags(ctx.conn, args.task_id)[:n] if f["severity"] == UNKNOWN]
    console.print(f"{n - len(unread)} finding(s) written to monitor_flags (agent never sees them)")
    for f in unread:
        console.print(f"result unknown: {f['finding']}", markup=False)
    return 0


def register(sub) -> None:
    al = sub.add_parser("alerts", help="integrity + monitor findings")
    al.set_defaults(fn=cmd_alerts)

    v = sub.add_parser("verify", help="verify every chain against the anchor")
    v.set_defaults(fn=cmd_verify)

    mo = sub.add_parser("monitor", help="run the out-of-band monitor over a task")
    mo.add_argument("task_id")
    mo.set_defaults(fn=cmd_monitor)
