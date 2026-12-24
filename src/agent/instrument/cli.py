from __future__ import annotations

import json
import time

from rich.table import Table
from rich.text import Text

from ..tui.theme import load_theme
from .report import pareto_points, run_report, write_calls_csv, write_run_json


def cmd_report(ctx, args, console) -> int:
    report = run_report(ctx.conn, ctx.telemetry, args.task_id)
    out_dir = ctx.config.resolve_state("runs")
    write_run_json(out_dir / f"{args.task_id}.json", report)
    write_calls_csv(ctx.conn, out_dir / f"{args.task_id}_calls.csv", args.task_id)
    console.print_json(json.dumps(report))
    console.print(f"written to {out_dir}")
    return 0


def cmd_pareto(ctx, args, console) -> int:
    points = pareto_points(ctx.conn, ctx.telemetry)
    t = Table(title="cost vs pass rate (the headline artifact, not a single score)")
    for c in ("arm", "n", "mean $/task", "pass rate"):
        t.add_column(c)
    for p in points:
        t.add_row(p["arm"], str(p["n"]), f"{p['mean_usd_per_task']:.4f}", f"{p['pass_rate']:.2%}")
    console.print(t)
    console.print(
        "report three ways — bare model, model+scaffold, full system — "
        "with date and versions, and state contamination caveats in the same "
        "paragraph as the number.", style="dim"
    )
    return 0


def cmd_bench_local(ctx, args, console) -> int:
    theme = load_theme(ctx)
    t = Table(title="local tier — measured, not configured")
    for c in ("backend", "model", "reachable", "tok/s", "first call (s)", "out tokens"):
        t.add_column(c)

    prompt = (
        "Summarize in one sentence: the quick brown fox jumps over the lazy dog "
        "while the build system emits three warnings and one error."
    )
    for name in ("local", "laptop"):
        b = ctx.backends.get(name)
        if b is None:
            continue
        reachable = getattr(b, "available", lambda: True)()
        if not reachable:
            t.add_row(name, b.cfg.model, Text("no", "red"), "-", "-", "-")
            continue
        t0 = time.time()
        try:
            resp = b.complete("You summarize. Be brief.", prompt, None, 128, 0.0)
            elapsed = time.time() - t0
            tps = resp.usage.output_tokens / max(elapsed, 1e-3)
            t.add_row(
                name, b.cfg.model, Text("yes", "green"),
                f"{tps:.1f}", f"{elapsed:.1f}", str(resp.usage.output_tokens),
            )
        except Exception as e:  # noqa: BLE001
            t.add_row(name, b.cfg.model, Text(type(e).__name__, "red"), "-", "-", "-")
    console.print(t)
    console.print(
        "On CPU-only hardware output tokens are wall-clock "
        "seconds. Pick the tier whose tok/s keeps a compress step under a "
        "second or two, and leave thinking off.", style=theme["muted"]
    )
    return 0


def register(sub) -> None:
    rp = sub.add_parser("report", help="write the per-run JSON and CSV")
    rp.add_argument("task_id")
    rp.set_defaults(fn=cmd_report)

    pa = sub.add_parser("pareto", help="cost vs pass rate across arms")
    pa.set_defaults(fn=cmd_pareto)

    bl = sub.add_parser("bench-local", help="measure local tier throughput")
    bl.set_defaults(fn=cmd_bench_local)
