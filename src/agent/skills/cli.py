from __future__ import annotations

import json
from pathlib import Path

from rich.table import Table

from .gate import decay_pass, evaluate_skill, promote


def _parse_drafted_from(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.lower() == "none":
        return []
    return [k.strip() for k in raw.split(",") if k.strip()]


def cmd_skills(ctx, args, console) -> int:
    from .gate import promotion_rate

    if args.declare_drafted_from:
        sid, raw = args.declare_drafted_from
        try:
            prov = ctx.skills.declare_drafted_from(sid, _parse_drafted_from(raw))
        except (KeyError, ValueError) as e:
            console.print(f"[red]{e}[/red]")
            return 1
        console.print(f"skill [bold]{sid[:12]}[/bold] declares drafted_from="
                      f"{prov['drafted_from']!r}")
        if prov["trials_before_declaration"]:
            console.print(f"[yellow]declared after {prov['trials_before_declaration']} "
                          "trials were recorded; that count is written beside it[/]")
        return 0

    if args.from_arsenal:
        from .arsenal import to_skill

        try:
            sid = to_skill(ctx, args.from_arsenal)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            return 1
        console.print(f"stored [bold]{sid[:12]}[/bold] as a candidate. Its drafting set is undeclared: "
                      f"bucephalus skills --declare-drafted-from {sid} KEYS|none, then paired trials")
        return 0

    if args.add:
        path = Path(args.add)
        if not path.exists():
            console.print(f"[red]no such file: {path}[/red]")
            return 1
        body = path.read_text(encoding="utf-8")
        provenance = {"drafted_by": "human", "source_file": str(path)}
        if args.drafted_from is not None:
            provenance["drafted_from"] = _parse_drafted_from(args.drafted_from)
        sid = ctx.skills.store(
            name=args.name or path.stem,
            body=body,
            contract={"applies_when": args.when or "(not stated)"},
            provenance=provenance,
            status="candidate",
        )
        console.print(f"stored [bold]{sid[:12]}[/bold] as a candidate")
        if args.drafted_from is None:
            console.print("[yellow]no --drafted-from: the gate refuses every paired "
                          "trial of this skill until its drafting set is declared "
                          f"(bucephalus skills --declare-drafted-from {sid} KEYS|none)[/]")
        console.print(
            f"next: run paired trials, then\n"
            f"  python bench/run.py paired {sid} --suite bench/tasks"
        )
        return 0

    if args.gate:
        decision = evaluate_skill(ctx, args.gate)
        console.print_json(json.dumps({"verdict": decision.verdict, "reason": decision.reason,
                                       "detail": decision.detail}))
        if decision.verdict == "promote" and args.yes:
            promote(ctx, args.gate, decision, human_approved=True)
            console.print("[green]promoted[/green]")
        elif decision.verdict == "promote":
            console.print("gate passed. promotion needs a human: re-run with --yes")
        return 0
    if args.decay:
        for a in decay_pass(ctx):
            console.print(f"{a['skill']}: {a['action']} ({a['why']})")
        return 0

    t = Table(title="skills")
    for c in ("name", "v", "status", "id"):
        t.add_column(c)
    for row in ctx.conn.execute(
        "SELECT name, version, status, id FROM skills ORDER BY name, version"
    ).fetchall():
        t.add_row(row[0], str(row[1]), row[2], row[3][:12])
    console.print(t)
    console.print_json(json.dumps(promotion_rate(ctx.conn)))
    return 0


def register(sub) -> None:
    sk = sub.add_parser("skills", help="list skills, add one, run the gate or decay")
    sk.add_argument("--add", metavar="SKILL.md", help="store a hand-written skill as a candidate")
    sk.add_argument("--name", help="skill name (defaults to the filename)")
    sk.add_argument("--when", help="one line: when this skill applies")
    sk.add_argument("--drafted-from", metavar="KEYS",
                    help="with --add: suite task keys the skill was drafted from, "
                         "comma-separated, or 'none'. Undeclared, the gate refuses "
                         "every paired trial of it")
    sk.add_argument("--declare-drafted-from", nargs=2, metavar=("SKILL_ID", "KEYS"),
                    help="declare an existing skill's drafting set - once; a "
                         "declaration is never overwritten")
    sk.add_argument("--from-arsenal", metavar="ITEM_ID",
                    help="store a verified, trusted arsenal item as a candidate skill")
    sk.add_argument("--gate", help="skill id to evaluate")
    sk.add_argument("--decay", action="store_true")
    sk.add_argument("--yes", action="store_true", help="human approval for promotion")
    sk.set_defaults(fn=cmd_skills)
