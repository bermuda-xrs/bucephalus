from __future__ import annotations


def cmd_tui(ctx, args, console) -> int:
    try:
        from .app import run as run_tui
    except ImportError:
        console.print("the TUI needs textual: pip install textual", style="red")
        return 1
    run_tui(ctx, args.task_id)
    return 0


def register(sub) -> None:
    tui = sub.add_parser("tui", help="terminal UI: live output, tools, budget")
    tui.add_argument("task_id", nargs="?", default=None)
    tui.set_defaults(fn=cmd_tui)
