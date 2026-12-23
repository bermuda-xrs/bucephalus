from __future__ import annotations


def _visible(text: str) -> str:
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _print_other(ctx, tier: str, console) -> None:
    for line in ctx.memory.other_lines(tier):
        console.print(f"  not a memory line, but the model reads it: {_visible(line)}", markup=False)


def cmd_memory(ctx, args, console) -> int:
    from .store import INTACT, MemoryChangedOutside, MemoryStore, check_fingerprint, forget, record_fingerprint

    if args.forget:
        removed = forget(ctx.memory, args.forget)
        for line in removed:
            console.print(f"forgotten {_visible(line)}", markup=False)
        if not removed:
            console.print("nothing matched")
        if check_fingerprint(ctx.memory) != INTACT:
            console.print("the rest was changed outside Bucephalus and is not accepted yet: read it with "
                          "`bucephalus memory`, then run `bucephalus memory --accept`")
        return 0

    if args.accept:
        before = check_fingerprint(ctx.memory)
        for tier in sorted(MemoryStore.FILES):
            for e in ctx.memory.entries(tier):
                console.print(f"  [{e.taint.value}] {_visible(e.text)}", markup=False)
            _print_other(ctx, tier, console)
        fp = record_fingerprint(ctx.memory)
        console.print(f"[green]accepted[/green] (was {before}) {fp[:16]}")
        return 0

    if args.consolidate:
        for tier in sorted(MemoryStore.FILES):
            try:
                out = ctx.memory.consolidate(tier)
            except MemoryChangedOutside as e:
                console.print(f"[red]refused:[/red] {e}")
                return 1
            console.print(f"{tier}: {out['before']} -> {out['after']} entries, "
                          f"{out['chars']}/{out['cap']} chars")
        return 0

    for tier in sorted(MemoryStore.FILES):
        entries = ctx.memory.entries(tier)
        chars = len(ctx.memory.read_raw(tier))
        console.print(f"[bold]{tier}[/bold]  {len(entries)} entries, "
                      f"{chars}/{ctx.memory.cap(tier)} chars")
        for e in entries:
            console.print(f"  [{e.taint.value}] {_visible(e.text)}", markup=False)
        _print_other(ctx, tier, console)
    console.print(f"[dim]{ctx.memory.root}[/dim]")
    return 0


def register(sub) -> None:
    mem = sub.add_parser("memory", help="show or correct persistent memory")
    mem.add_argument("--forget", help="remove entries containing this text")
    mem.add_argument("--consolidate", action="store_true")
    mem.add_argument("--accept", action="store_true",
                     help="bless the files as they are now (after a hand edit)")
    mem.set_defaults(fn=cmd_memory)
