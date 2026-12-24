from __future__ import annotations

from ...kernel.types import Taint
from .spec import _STR, ToolSpec, reader


def tool_memory_read(ctx, task, tier: str = "memory") -> dict:
    from ...memory.store import MemoryStore

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}; expected "
                                      f"one of {sorted(MemoryStore.FILES)}"}
    frozen = ctx.freeze_memory(task.id) if task is not None else {}
    return {"ok": True, "tier": tier, "content": frozen.get(tier, ""),
            "note": ("this is the snapshot taken at task start, which is what "
                     "is in your prompt; writes this turn are not in it")}


MEMORY_READ = ToolSpec(
    "memory_read",
    tool_memory_read,
    {"type": "object", "properties": {"tier": _STR}, "required": []},
    side_effecting=False,
    max_arg_taint=Taint.UNTRUSTED,
    output_taint=Taint.TRUSTED,
    description="read persistent memory (already in your prompt)",
)


def tool_memory_write(ctx, task, text: str, tier: str = "memory") -> dict:
    from ...memory.store import MemoryChangedOutside, MemoryStore, MemoryTooLarge, UntrustedMemoryRefused
    from ...runlock import RunLockBusy

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}"}
    if ctx.config.isolate_retrieval:
        return {"ok": False,
                "error": ("persistent memory is disabled for measurement "
                          "runs: a fact written by one arm of a paired trial "
                          "would be in the other arm's prompt")}
    taint = (ctx.taint_tracker(task.id).taint_of(text)
             if task is not None else Taint.USER)
    try:
        out = ctx.memory.write(tier, text, taint)
    except UntrustedMemoryRefused as e:
        return {"ok": False, "error": str(e), "taint": taint.value}
    except (MemoryChangedOutside, MemoryTooLarge, RunLockBusy, ValueError) as e:
        return {"ok": False, "error": str(e)}

    from ...kernel.search import sync_memory

    sync_memory(ctx.conn, ctx.memory)
    if task is not None:
        ctx.log.append(task.id, "memory.written",
                       {"tier": tier, "taint": taint.value,
                        "fingerprint": ctx.memory.fingerprint(),
                        "consolidated": len(out["consolidated"])})
    out["ok"] = True
    out["visible"] = "next session or compression boundary, not this turn"
    return out


MEMORY_WRITE = ToolSpec(
    "memory_write",
    tool_memory_write,
    {"type": "object", "properties": {"text": _STR, "tier": _STR},
     "required": ["text"]},
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description="remember a fact for future sessions",
)


def tool_memory_consolidate(ctx, task, tier: str = "memory") -> dict:
    from ...memory.store import MemoryChangedOutside, MemoryStore, MemoryTooLarge
    from ...runlock import RunLockBusy

    if tier not in MemoryStore.FILES:
        return {"ok": False, "error": f"unknown memory tier {tier!r}"}
    if ctx.config.isolate_retrieval:
        return {"ok": False, "error": "persistent memory is disabled for "
                                      "measurement runs"}
    try:
        out = ctx.memory.consolidate(tier)
    except (MemoryChangedOutside, MemoryTooLarge, RunLockBusy) as e:
        return {"ok": False, "error": str(e)}
    from ...kernel.search import sync_memory

    sync_memory(ctx.conn, ctx.memory)
    if task is not None:
        ctx.log.append(task.id, "memory.consolidated",
                       {"tier": tier, "dropped": len(out["dropped"]),
                        "fingerprint": ctx.memory.fingerprint()})
    out["ok"] = True
    return out


MEMORY_CONSOLIDATE = ToolSpec(
    "memory_consolidate",
    tool_memory_consolidate,
    {"type": "object", "properties": {"tier": _STR}, "required": []},
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description="de-duplicate memory and evict the oldest if over cap",
)


EXPAND_CHARS = 4000


FIND_LAYERS = ("ledger", "history", "arsenal")


FIND_NOTES = {
    "ledger": "expand(id) returns an entry; each keeps the taint it had",
    "history": "results are UNTRUSTED: this is prior content re-entering a new context, not a trusted memory",
    "arsenal": "expand(id) returns the code; in run_code, `from arsenal import <id>` imports an importable one",
}


ARSENAL_OFF = {"ok": False, "error": "the arsenal is disabled for measurement runs"}


def _ledger_hit(ctx, h) -> dict:
    return {"id": h.id, "kind": h.kind, "snippet": h.snippet, "taint": h.taint.value}


def _history_hit(ctx, h) -> dict:
    from ...kernel.search import _session_of, summarise_contract

    snippet = h.snippet
    if h.kind == "contract":
        snippet = summarise_contract(
            ctx.conn.execute("SELECT contract_json FROM tasks WHERE id = ?", (h.id,)).fetchone()[0])
    at = ctx.conn.execute(
        "SELECT c.id, c.title, x.position FROM conversation_tasks x JOIN conversations c ON c.id = x.conversation_id "
        "WHERE x.task_id = ?", (h.task_id,)).fetchone()
    return {"id": h.id, "task_id": h.task_id, "session_id": _session_of(ctx.conn, h.task_id), "kind": h.kind,
            "created_at": h.created_at, "snippet": snippet, "taint": h.taint.value,
            "conversation": {"id": at[0], "title": at[1], "position": at[2]} if at else None}


def _arsenal_hit(ctx, h) -> dict | None:
    from ...skills.arsenal import load

    item = load(ctx, h.id)
    return item and {"id": h.id, "signature": item["signature"], "status": item["status"],
                     "importable": item["importable"], "taint": item["taint"]}


def tool_find(ctx, task, query: str, layer: str, limit: int = 5, offset: int = 0) -> dict:
    from ...kernel import search as search_mod
    from ...kernel.scope import task_tree, visible_tasks
    from ...skills.arsenal import isolated

    if layer not in FIND_LAYERS:
        return {"ok": False, "error": f"unknown layer {layer!r}; expected one of {', '.join(FIND_LAYERS)}"}
    if layer == "arsenal" and isolated(ctx):
        return ARSENAL_OFF
    if layer == "ledger":
        tasks = task_tree(ctx.conn, task.id) if task is not None else set()
    else:
        tasks = visible_tasks(ctx, task) if layer == "history" else None
    try:
        hits = search_mod.find(ctx.conn, query, layers=(layer,), limit=limit, offset=offset, tasks=tasks)
    except (search_mod.SearchUnavailable, ValueError) as e:
        return {"ok": False, "error": str(e)}
    hit = {"ledger": _ledger_hit, "history": _history_hit, "arsenal": _arsenal_hit}[layer]
    results = [r for r in (hit(ctx, h) for h in hits) if r]
    return {"ok": True, "query": query, "layer": layer, "results": results, "count": len(results),
            "taint": "untrusted", "note": FIND_NOTES[layer],
            **({"left_out": skipped} if (skipped := search_mod.left_out(query)) else {})}


FIND = reader(
    "find", tool_find,
    {"type": "object",
     "properties": {"query": _STR, "layer": {"type": "string", "enum": list(FIND_LAYERS)},
                    "limit": {"type": "integer"}, "offset": {"type": "integer"}},
     "required": ["query", "layer"]},
    description="search one layer for ids with short snippets: ledger is everything this task saw, "
                "compacted or not; history is goals, answers and actions from earlier sessions; "
                "arsenal is saved code, found by what it does")


def _artifact(ctx, task, id: str) -> dict:  # noqa: A002
    from ...kernel.scope import visible_tasks, wrote_artifact
    from ...ledger.artifacts import read_artifact

    art = read_artifact(ctx.conn, id)
    if art is None:
        return {"ok": False, "error": f"no such artifact: {id}"}
    allowed = visible_tasks(ctx, task)
    if allowed is not None and art.get("task_id") not in allowed and not wrote_artifact(ctx.conn, allowed, id):
        return {"ok": False, "error": f"artifact {id} belongs to another task attempt and is out of scope for this run"}
    return {"ok": True, "id": id, "content": art["content"], "taint": art["taint"].value}


def _arsenal_item(ctx, id: str) -> dict:  # noqa: A002
    from ...skills.arsenal import isolated, load

    if isolated(ctx):
        return ARSENAL_OFF
    item = load(ctx, id)
    if item is None:
        return {"ok": False, "error": f"no arsenal item {id!r}"}
    code = item.pop("code")
    return {"ok": True, **item, "content": code}


def tool_expand(ctx, task, id: str, page: int = 0) -> dict:  # noqa: A002
    from ...skills.arsenal import ID

    r = _arsenal_item(ctx, id) if ID.fullmatch(id) else _artifact(ctx, task, id)
    if not r["ok"]:
        return r
    text, page = r["content"], max(0, int(page))
    pages = max(1, -(-len(text) // EXPAND_CHARS))
    return {**r, "content": text[page * EXPAND_CHARS:(page + 1) * EXPAND_CHARS], "page": page, "pages": pages}


EXPAND = reader(
    "expand", tool_expand,
    {"type": "object", "properties": {"id": _STR, "page": {"type": "integer"}}, "required": ["id"]},
    description=f"read back a ledger entry, artifact or arsenal item by id, {EXPAND_CHARS} characters a page")


def tool_arsenal_save(ctx, task, code: str, test: str, signature: str, description: str,
                      source_url: str = "") -> dict:
    from ...skills.arsenal import isolated, save

    if isolated(ctx):
        return ARSENAL_OFF
    return save(ctx, task, code, test, signature, description, source_url)


ARSENAL_SAVE = ToolSpec(
    "arsenal_save",
    tool_arsenal_save,
    {"type": "object",
     "properties": {"code": _STR, "test": _STR, "signature": _STR, "description": _STR,
                    "source_url": _STR},
     "required": ["code", "test", "signature", "description"]},
    side_effecting=True,
    max_arg_taint=Taint.UNTRUSTED,
    output_taint=Taint.UNTRUSTED,
    description=("save reusable code with an assert-based test that exercises it; the test runs in the "
                 "sandbox and only a passing one makes the code importable. Give source_url for code "
                 "from the web"),
)


SPECS = (MEMORY_READ, MEMORY_WRITE, MEMORY_CONSOLIDATE, FIND, EXPAND, ARSENAL_SAVE,)
