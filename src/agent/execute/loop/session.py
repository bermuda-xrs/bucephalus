from __future__ import annotations

import json

from ...kernel.events import sha256_hex
from ...kernel.integrity import IntegrityError
from ...kernel.types import Taint, join_taint
from ...ledger.artifacts import read_artifact, remember, write_artifact
from ...ledger.compact import compact
from ...ledger.entries import LedgerEntry, render_tail
from ...security.capabilities import gate_tool_call, render_preview
from ...security.exposure import ToolNotExposed
from ...security.exposure import check as exposure_check
from ...tokens import count_tokens
from ... import stream
from .dispatch import _adjudicate, _hooked_perform
from .protocol import _envelope, parse_action


FLUSH_NOTE = """\
<note>
The older observations above are about to be compacted: they will be replaced
by references you can expand. If a fact in them must outlive this task,
persist it now with ONE memory_write action; it will be in your context from
the next step. If nothing needs keeping, reply with the single word NOTHING.
</note>"""


def _flush_memory(ctx, task, builder, prefix: str, entries, step: int, plan):
    if ctx.config.isolate_retrieval:
        return [], {"flush": "skipped", "why": "tier 1 is disabled under isolation"}
    try:
        exposure_check(ctx.tool_policy(task.id), "memory_write")
    except ToolNotExposed as e:
        return [], {"flush": "skipped", "why": str(e)}

    backend = ctx.router.choose("step", task, step)
    tail, schema = _envelope(ctx, backend, render_tail(entries) + "\n\n" + FLUSH_NOTE)
    ctx.log.append(task.id, "model.called",
                   {"backend": backend.name, "purpose": "memory_flush",
                    "step": step, "prefix_fp": builder.fingerprint()})
    resp = ctx.call_model(task, backend, "memory_flush",
                          prefix=prefix, tail=tail, tools=ctx.tools.schemas(),
                          max_tokens=backend.default_max_tokens(),
                          temperature=0.0, schema=schema,
                          on_chunk=stream.token_sink(task.id))
    ctx.log.append(task.id, "model.returned",
                   {"backend": backend.name, "purpose": "memory_flush",
                    "output_tokens": resp.usage.output_tokens})

    parsed = parse_action(resp.text)
    if parsed.kind != "action" or parsed.tool != "memory_write":
        return [], {"flush": "nothing"}

    tool = ctx.tools.get("memory_write")
    d = gate_tool_call(ctx, task, tool, parsed.args, phase="execute")
    if d.verdict == "needs_approval":
        d = _adjudicate(ctx, task, tool, parsed.args, d, step, plan, park=False)
    if d.verdict != "allow":
        ctx.log.append(task.id, "memory.flush_refused",
                       {"step": step, "reason": d.reason,
                        "preview": render_preview(tool, parsed.args)})
        return [LedgerEntry.observation(
            "A fact offered to persistent memory before compaction was "
            f"REFUSED: {d.reason}. It was not stored, and the observations it "
            "came from are now references only.",
            taint=Taint.TRUSTED, label="memory_flush")], \
            {"flush": "refused", "why": d.reason}

    before = ctx.memory.fingerprint()
    entry, _ = _hooked_perform(ctx, task, tool, "memory_write", parsed.args, step)
    if ctx.memory.fingerprint() == before:
        return [entry], {"flush": "failed"}
    text = str(parsed.args.get("text", ""))
    return [entry, LedgerEntry.observation("Remembered: " + text, taint=ctx.taint_tracker(task.id).taint_of(text),
                                           label="memory_flush")], {"flush": "written"}


def _session_boundary(ctx, task, entries, window, step, plan, memory, builder, prefix) -> list[LedgerEntry]:
    flushed, record = _flush_memory(ctx, task, builder, prefix, entries, step, plan)
    b = ctx.backends.get("cloud")
    entries = compact(entries, target_tokens=max(0, int(window * 0.20) - count_tokens(prefix)),
                      objective=task.contract.goal if b is not None and b.cfg.on("evidence_pins") else None,
                      remember=lambda e: remember(ctx.conn, task.id, e)) + flushed
    tombstoned = sum(1 for e in entries if e.kind == "tombstone")
    seed = write_artifact(
        ctx.conn, task.id, "session_seed", render_tail(entries),
        join_taint(*(e.taint for e in entries)), {"step": step})
    ctx.rotate_session(task.id, seed, {**record, "step": step, "tombstoned": tombstoned}, keep=memory)
    return entries


def _read_seed(ctx, task, seed: dict) -> list[dict]:
    parts = []
    while seed is not None:
        art = read_artifact(ctx.conn, seed["artifact"])
        if art is None or sha256_hex(art["content"]) != seed["sha256"]:
            raise IntegrityError(
                f"park seed for {task.id} does not match the hash on its chain; "
                "refusing to show the model a tail nobody can vouch for")
        part = json.loads(art["content"])
        seed = part.pop(0)["same_as"] if part and "same_as" in part[0] else None
        parts.append((seed["entries"] if seed else 0, part))
    out: list[dict] = []
    for same, part in reversed(parts):
        out = out[:same] + part
    return out


def _stored_before(ctx, task) -> tuple[dict | None, list[dict]]:
    last = ctx.log.last(task.id, "checkpoint.shadow")
    try:
        return (last["payload"], _read_seed(ctx, task, last["payload"])) if last else (None, [])
    except IntegrityError:  # nothing is built on a damaged one
        return None, []


def _seed_record(ctx, task, entries: list[LedgerEntry], kind: str = "park_seed") -> dict:
    full = [{"kind": e.kind, "content": e.content, "artifact_id": e.artifact_id,
             "taint": e.taint.value, "pinned": e.pinned, "label": e.label,
             "exact_strings": list(e.exact_strings), "replaces": list(e.replaces)} for e in entries]
    since, before = _stored_before(ctx, task) if kind == "rewind_seed" else (None, [])
    same = next((i for i, (a, b) in enumerate(zip(before, full)) if a != b), min(len(before), len(full)))
    if same:
        # version 31 and older read this entry as a note, and do not follow it
        full[:same] = [{"kind": "note", "content": f"[{same} earlier entries are not shown: a newer version of Bucephalus stored them]",
                        "taint": Taint.TRUSTED.value,
                        "same_as": {"artifact": since["artifact"], "sha256": since["sha256"], "entries": same}}]
    payload = json.dumps(full, sort_keys=True)
    aid = write_artifact(ctx.conn, task.id, kind, payload,
                         join_taint(*(e.taint for e in entries)),
                         {"entries": len(entries)})
    return {"artifact": aid, "sha256": sha256_hex(payload), "entries": len(entries)}


def _write_park_seed(ctx, task, entries: list[LedgerEntry]) -> None:
    ctx.log.append(task.id, "task.park_seed", _seed_record(ctx, task, entries))


def _checkpoint(ctx, task, step: int, entries: list[LedgerEntry], only_if_changed: bool = False) -> None:
    if not ctx.config.mechanisms.shadow_checkpoints:
        return
    from ..rewind import save_files
    from ..shadow import ShadowRepo, ShadowSlow, ShadowUnavailable

    try:
        last = ctx.log.last(task.id, "checkpoint.shadow") if only_if_changed else None
        sha = save_files(ctx, task, f"step {step}")
        if last and (was := last["payload"].get("sha")) and sha and not ShadowRepo.for_task(ctx, task).changed(was, sha):
            return
    except (ShadowUnavailable, OSError) as e:
        ctx.log.append(task.id, "checkpoint.skipped",
                       {"step": step, "why": str(e)[:200], **({"slow": True} if isinstance(e, ShadowSlow) else {})})
        return
    ctx.log.append(task.id, "checkpoint.shadow",
                   {"step": step, "sha": sha, **_seed_record(ctx, task, entries, "rewind_seed")})


_MAX_LISTED = 100
RESUMED = "This task was resumed."


def _is_plan(kind: str, content: str) -> bool:
    return kind == "note" and content.startswith("Approved plan:")


def _restore_park_seed(ctx, task, fresh: list[LedgerEntry]) -> list[LedgerEntry]:
    out: list[LedgerEntry] = []
    restored = 0
    row = ctx.log.last(task.id, "task.park_seed")
    seed = row["payload"] if row else None
    if seed is not None:
        stored = _read_seed(ctx, task, seed)
        already = {e.content for e in fresh}
        planned = any(_is_plan(e.kind, e.content) for e in fresh)
        history = next((e for e in fresh if e.label == "conversation"), None)
        tracker = ctx.taint_tracker(task.id)
        for d in stored:
            if d["kind"] == "note" and (d["content"] in already or d["content"].startswith(RESUMED)
                                        or planned and _is_plan(d["kind"], d["content"])):
                continue
            if history is not None and d.get("label") == "conversation" and d.get("artifact_id") == history.artifact_id:
                continue
            e = LedgerEntry(kind=d["kind"], content=d["content"],
                            artifact_id=d.get("artifact_id"), taint=Taint(d["taint"]),
                            pinned=bool(d.get("pinned")), label=d.get("label", ""),
                            exact_strings=list(d.get("exact_strings") or []),
                            replaces=list(d.get("replaces") or []))
            tracker.observe(e.content, e.taint)
            out.append(e)
            restored += 1

    ids = ctx.log.select(
        "json_extract(e.payload_json, '$.id'), json_extract(a.origin_json, '$.tool')",
        "e JOIN artifacts a ON a.id = json_extract(e.payload_json, '$.id') "
        "WHERE e.task_id = ? AND e.type = 'artifact.written' ORDER BY e.seq",
        (task.id,))
    shown = ids[-_MAX_LISTED:]
    if shown:
        more = (f"\n  ({len(ids) - len(shown)} earlier not listed)"
                if len(ids) > len(shown) else "")
        out.append(LedgerEntry.note(
            f"{RESUMED} It made {len(ids)} observation(s) before; "
            "each can be read back with expand(id):\n"
            + "\n".join(f"  {aid}  {tool or '?'}" for aid, tool in shown) + more))
    if seed is not None or shown:
        ctx.log.append(task.id, "task.seed_restored",
                       {"artifact": seed["artifact"] if seed else None,
                        "entries": restored, "ids_listed": len(shown)})
    return out
