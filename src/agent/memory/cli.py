from __future__ import annotations

from ..runlock import RunLockBusy
from .store import (BUSY, INTACT, MemoryChangedOutside, MemoryStore, MemoryTooLarge, check_fingerprint, forget,
                    parse_entries, record_fingerprint)


def _visible(text: str) -> str:
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _print_lines(ctx, tier: str, text: str, console) -> None:
    for e in parse_entries(text):
        console.print(f"  [{e.taint.value}] {_visible(e.text)}", markup=False)
    for line in ctx.memory.other_lines(tier, text):
        console.print(f"  not a memory line, but the model reads it: {_visible(line)}", markup=False)


def cmd_memory(ctx, args, console) -> int:
    try:
        return _memory(ctx, args, console)
    except RunLockBusy:
        console.print(f"refused: {BUSY}", style="red")
        return 1


def _memory(ctx, args, console) -> int:
    from ..kernel.search import sync_memory

    if args.forget:
        removed = forget(ctx.memory, args.forget)
        sync_memory(ctx.conn, ctx.memory)
        for line in removed:
            console.print(f"forgotten {_visible(line)}", markup=False)
        if not removed:
            console.print("nothing matched")
        if check_fingerprint(ctx.memory) != INTACT:
            console.print("the rest was changed outside Bucephalus and is not accepted yet: read it with "
                          "`bucephalus memory`, then run `bucephalus memory --accept`")
        return 0

    if args.accept:
        texts = ctx.memory.texts()
        before = check_fingerprint(ctx.memory, texts)
        for tier in sorted(MemoryStore.FILES):
            _print_lines(ctx, tier, texts[tier], console)
        try:
            fp = record_fingerprint(ctx.memory, ctx.memory.fingerprint(texts) if args.accept is True else args.accept)
        except MemoryChangedOutside as e:
            console.print(f"refused: {e}", style="red")
            return 1
        sync_memory(ctx.conn, ctx.memory)
        console.print(f"accepted (was {before}) {fp[:16]}", style="green")
        return 0

    if args.consolidate:
        code = 0
        for tier in sorted(MemoryStore.FILES):
            try:
                out = ctx.memory.consolidate(tier)
            except MemoryChangedOutside as e:
                console.print(f"refused: {e}", style="red")
                return 1
            except MemoryTooLarge as e:
                console.print(f"refused: {e}", style="red")
                code = 1
                continue
            sync_memory(ctx.conn, ctx.memory)
            console.print(f"{tier}: {out['before']} -> {out['after']} entries, "
                          f"{out['chars']}/{out['cap']} chars")
            for line in out["dropped"]:
                console.print(f"  dropped {_visible(line)}", markup=False)
        return code

    texts = ctx.memory.texts()
    for tier in sorted(MemoryStore.FILES):
        console.print(f"{tier}  {len(parse_entries(texts[tier]))} entries, "
                      f"{len(texts[tier])}/{ctx.memory.cap(tier)} chars")
        _print_lines(ctx, tier, texts[tier], console)
    if check_fingerprint(ctx.memory, texts) != INTACT:
        console.print("not accepted yet. To accept exactly what is shown here: bucephalus memory --accept "
                      f"{ctx.memory.fingerprint(texts)[:16]}")
    console.print(str(ctx.memory.root), style="dim")
    return 0


def register(sub) -> None:
    mem = sub.add_parser("memory", help="show or correct persistent memory")
    mem.add_argument("--forget", help="remove entries containing this text")
    mem.add_argument("--consolidate", action="store_true")
    mem.add_argument("--accept", nargs="?", const=True, metavar="FINGERPRINT",
                     help="bless the files after a hand edit; with the fingerprint that `memory` prints, only if they "
                          "are still what it showed")
    mem.set_defaults(fn=cmd_memory)
