from __future__ import annotations

import json
import re

from ...kernel.types import Taint, join_taint
from ...ledger.entries import LedgerEntry
from ...shown import cut
from ..evidence import WRITERS
from ..tools.spec import say
from .checks import _named, _unread_pages
from .protocol import CARRY_MAX


CARRY_NOTE = "Your notes, carried across steps and compaction (you wrote them; keep what you will need):"


def _update_carry(ctx, task, entries: list, text: str) -> None:
    text = text.strip()[:CARRY_MAX]
    if not text:
        return
    taint = join_taint(Taint.TRUSTED, *(e.taint for e in entries if e.kind in ("observation", "tombstone")))
    entries[:] = [e for e in entries if e.label != "carry"]
    note = LedgerEntry.observation(CARRY_NOTE + chr(10) + text, taint=taint, label="carry")
    note.pinned = True
    entries.append(note)
    ctx.taint_tracker(task.id).observe(text, taint)
    ctx.log.append(task.id, "carry.updated", {"chars": len(text), "taint": taint.value})


STUCK_SAY = {
    "alternation": "You are alternating between the same two calls and nothing changes. Stop and try a different "
                   "approach, or answer with what you have.",
    "same_error": "The last three calls to {tool} failed the same way. Do not retry it as it is: change the "
                  "arguments, use another tool, or answer.",
    "no_tool": "Four steps have passed without a tool call. Call a tool now, in the required format, or answer.",
}


def _error_of(obs) -> str | None:
    c = obs.content or ""
    if c.startswith(("DENIED", "REFUSED", "no such tool")):
        return c.split(chr(10), 1)[0][:200]
    try:
        d = json.loads(c)
    except ValueError:
        return None
    return str(d.get("error"))[:200] if isinstance(d, dict) and d.get("ok") is False else None


def _stuck_patterns(ctx, task, entries: list, history: list, warned: set, step: int) -> None:
    found = {}
    h = history
    if len(h) >= 4 and all(x["ran"] for x in h[-4:]) and h[-1]["key"] == h[-3]["key"] != h[-2]["key"] == h[-4]["key"]:
        found["alternation"] = {}
    ran = [x for x in h if x["ran"]][-3:]
    sig = [(x["tool"], re.sub(r"\S*[/\\]\S*|\d+", "#", x["error"])) for x in ran if x["error"]]
    if len(sig) == 3 and len(ran) == 3 and len(set(sig)) == 1:
        found["same_error"] = {"tool": sig[0][0]}
    if len(h) >= 4 and not any(x["ran"] for x in h[-4:]):
        found["no_tool"] = {}
    warned.intersection_update(found)
    for kind, fmt in found.items():
        if kind in warned:
            continue
        warned.add(kind)
        ctx.log.append(task.id, "stuck.warned", {"step": step, "kind": kind})
        entries.append(LedgerEntry.observation(say(ctx, STUCK_SAY[kind].format(**fmt)), taint=Taint.TRUSTED,
                                               label="stuck"))


PROGRESS_HEAD = "Progress (kept by the harness):"


def _update_progress(ctx, task, entries: list, step: int) -> None:
    read, written = [], []
    for (origin,) in ctx.conn.execute("SELECT origin_json FROM artifacts WHERE task_id=? AND kind='tool_output' "
                                      "ORDER BY created_at, rowid", (task.id,)):
        o = json.loads(origin)
        path = (o.get("args") or {}).get("path")
        if not path:
            continue
        bucket = written if o.get("tool") in WRITERS else read if o.get("tool") == "read_file" else None
        if bucket is not None and path not in bucket:
            bucket.append(path)
    unread = _unread_pages(ctx, task)
    lines = [PROGRESS_HEAD, f"- objective: {cut(task.contract.goal, 240)}",
             f"- steps used: {step + 1} of {ctx.config.limits.max_steps}",
             "- files read: " + (", ".join(read) or "none"), "- files written: " + (", ".join(written) or "none")]
    if unread:
        lines.append("- unread pages: " + _named(unread))
    checklist = next((e for e in entries if e.label == "checklist"), None)
    if checklist is not None:
        lines.append("- checklist: " + checklist.content.split(chr(10), 1)[-1].replace(chr(10), "; ")[:300])
    taint = join_taint(Taint.USER, *([checklist.taint] if checklist is not None else []),
                       ctx.taint_tracker(task.id).args_taint({"paths": read + written}))
    text = chr(10).join(lines)
    note = LedgerEntry.observation(text, taint=taint, label="progress")
    note.pinned = True
    ctx.taint_tracker(task.id).observe(text, taint)
    entries[:] = [e for e in entries if e.label != "progress"] + [note]


STUCK_WARN = 3
STUCK_HALT = 6


def _last_receipt_seq(ctx, task) -> int:
    e = ctx.log.last(task.id, "tool.receipt")
    return e["seq"] if e else 0


def _changed_since(ctx, task, seq: int) -> bool:
    row = ctx.log.last(task.id, "tool.receipt", since=seq)
    return bool(row and row["payload"].get("changed"))


def _any_change_since(ctx, task, seq: int) -> bool:
    return ctx.log.has(task.id, "tool.receipt", since=seq, match={"changed": True})


def _warn_if_stuck(ctx, task, entries, step, repeats, parsed) -> None:
    if repeats != STUCK_WARN:
        return
    ctx.log.append(task.id, "stuck.warned", {"step": step, "kind": parsed.kind, "tool": parsed.tool,
                                             "repeats": repeats})
    entries.append(LedgerEntry.observation(
        f"You have now made this exact same call {repeats} times and nothing has changed. Change approach: "
        f"try something different, or answer with what you have. At {STUCK_HALT} the task is stopped.",
        taint=Taint.TRUSTED, label="stuck"))


def _with_checklist(ctx, task, entries, args) -> list[LedgerEntry]:
    from ..tools.run import render_checklist

    note = LedgerEntry.note("Your working checklist (the approved plan is unchanged):" + chr(10)
                            + render_checklist(args["items"][:30]), pinned=True)
    note.label = "checklist"
    note.taint = ctx.taint_tracker(task.id).args_taint(args)
    return [e for e in entries if e.label != "checklist"] + [note]
