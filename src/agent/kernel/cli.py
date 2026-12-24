from __future__ import annotations

import json


def cmd_search(ctx, args, console) -> int:
    from . import search as search_mod

    if args.rebuild:
        n = search_mod.rebuild(ctx.conn)
        console.print(f"search index rebuilt from the log: {n} rows")
        return 0

    status = search_mod.verify(ctx.conn)
    if args.verify:
        console.print_json(json.dumps(status))
        return 0 if status["consistent"] else 1
    if not status["consistent"]:
        console.print(
            f"[yellow]index has {status['indexed']} rows against "
            f"{status['expected']} expected — run `bucephalus search --rebuild`. "
            f"Results below may be incomplete.[/yellow]")

    if not args.query:
        console.print("nothing to search for; pass a query or --rebuild")
        return 2
    try:
        hits = search_mod.find(ctx.conn, " ".join(args.query), layers=("history",),
                               limit=args.limit, offset=args.offset)
    except search_mod.SearchUnavailable as e:
        console.print(f"[red]{e}[/red]")
        return 2
    if skipped := search_mod.left_out(" ".join(args.query)):
        console.print(skipped, markup=False)
    if not search_mod.any_of(" ".join(args.query)):
        return 2
    if not hits:
        console.print("no matches")
        return 0
    for h in hits:
        body = h.snippet
        if h.kind == "contract":
            row = ctx.conn.execute(
                "SELECT contract_json FROM tasks WHERE id = ?", (h.id,)
            ).fetchone()
            if row:
                body = search_mod.summarise_contract(row[0])
        console.print(f"[dim]{search_mod._session_of(ctx.conn, h.task_id)[:12]}·{h.task_id[:12]} "
                      f"{h.kind}[/dim]  {body}")
    console.print(f"[dim]{len(hits)} result(s), taint=untrusted[/dim]")
    return 0


def cmd_lineage(ctx, args, console) -> int:
    from . import sessions

    rows = sessions.for_task(ctx.conn, args.task_id)
    if not rows:
        console.print("no sessions for that task")
        return 1
    for r in rows:
        chain = " -> ".join(s[:10] for s in sessions.lineage(ctx.conn, r["id"]))
        console.print(f"{r['id']}  {r['status']:<6} {r['opened_reason']:<8} {chain}")
    return 0


def cmd_snapshot(ctx, args, console) -> int:
    from .db import snapshot

    out = snapshot(ctx.conn, args.dest)
    console.print(f"snapshot written to {out} (WAL-safe, via the backup API)")
    return 0


def register(sub) -> None:
    sr = sub.add_parser("search", help="search goals and answers from earlier runs")
    sr.add_argument("query", nargs="*")
    sr.add_argument("--limit", type=int, default=10)
    sr.add_argument("--offset", type=int, default=0)
    sr.add_argument("--rebuild", action="store_true",
                    help="rebuild the index from the log; the log always wins")
    sr.add_argument("--verify", action="store_true",
                    help="report index/log agreement without changing either")
    sr.set_defaults(fn=cmd_search)

    lin = sub.add_parser("lineage", help="a task's sessions, parent to child")
    lin.add_argument("task_id")
    lin.set_defaults(fn=cmd_lineage)

    snp = sub.add_parser("snapshot", help="copy the database as evidence, WAL-safe")
    snp.add_argument("dest", help="where to write the copy; never overwritten")
    snp.set_defaults(fn=cmd_snapshot)
