from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path


def memory(ctx) -> dict:
    from ..memory.store import MemoryStore, check_fingerprint, parse_entries

    m = ctx.memory
    texts = m.texts()  # read once: the fingerprint must be the one of the text on the page
    tiers = []
    for tier in sorted(MemoryStore.FILES):
        tiers.append({"tier": tier, "file": MemoryStore.FILES[tier][0],
                      "chars": len(texts[tier]), "cap": m.cap(tier),
                      "entries": [{"taint": e.taint.value, "text": e.text}
                                  for e in parse_entries(texts[tier])], "other": m.other_lines(tier, texts[tier])})
    return {"root": str(m.root), "blessing": check_fingerprint(m, texts), "fingerprint": m.fingerprint(texts), "tiers": tiers}


def accept_memory(ctx, shown: str) -> dict:
    from ..memory.store import check_fingerprint, record_fingerprint

    before = check_fingerprint(ctx.memory)
    fp = record_fingerprint(ctx.memory, shown)
    return {"before": before, "blessing": check_fingerprint(ctx.memory), "fingerprint": fp}


def schedules(ctx) -> dict:
    from .. import schedule as sched

    rows = []
    for s in sched.active(ctx.conn):
        missed = ctx.conn.execute(
            "SELECT COUNT(*) FROM schedule_firings WHERE schedule_id=? AND outcome='missed'",
            (s["id"],)).fetchone()[0]
        contract = json.loads(s["contract_json"])
        rows.append({"id": s["id"], "spec": s["spec"], "goal": contract.get("goal", ""),
                     "scope": (contract.get("artifact_scope") or ["work"])[0],
                     "next_fire": sched.next_fire(ctx.conn, s), "missed": missed,
                     "paused": bool(s["paused_at"]),
                     "sealed": sched.sealed(ctx.anchor, s)})
    return {"schedules": rows, "parked": sched.notifications(ctx.conn, unseen_only=False)[:50]}


def channels(ctx) -> dict:
    from ..channel.telegram import allowed_senders, recent_drops
    from ..github.intake import listed

    tg = ctx.config.channels.telegram
    return {"telegram": {"enabled": tg.enabled, "allowed_senders": list(tg.allowed_senders)},
            "allowed": allowed_senders(ctx.conn, tg),
            "drops": recent_drops(ctx.conn, limit=50),
            "github": {"merge": ctx.config.github.policy.merge,
                       "lists": {lst: listed(ctx.conn, lst) for lst in ("trigger", "merge")}}}


SWEEP_MAX_AGE_S = 30.0
SWEEP_SHARE = 0.01  # reading every record again takes at most this share of the time


def integrity_findings(ctx, again: bool = False) -> list[dict]:
    import hashlib

    from ..kernel.integrity import verify_all, verify_memory

    try:
        anchor_id = hashlib.sha256(Path(ctx.anchor.path).read_bytes()).hexdigest()
    except OSError:
        anchor_id = None
    key = (ctx.conn.execute("PRAGMA data_version").fetchone()[0],
           ctx.conn.total_changes, anchor_id)
    # a record that was changed or removed, or a trigger that was taken away, calls for a full reading at once
    edits = (ctx.conn.execute("SELECT n FROM event_edits").fetchone(), ctx.conn.execute("PRAGMA schema_version").fetchone()[0])
    cached = getattr(ctx, "_integrity_sweep", None)
    now = time.monotonic()
    if again or cached is None or now >= cached[2] or edits != cached[4]:
        seen = {}
        findings = verify_all(ctx.conn, ctx.log, ctx.anchor, seen=seen)
        due = time.monotonic() + max(SWEEP_MAX_AGE_S, (time.monotonic() - now) / SWEEP_SHARE)
        cached = ctx._integrity_sweep = (key, findings, due, seen, edits)
    elif cached[0] != key:  # between two full readings, only the records that are new
        cached = ctx._integrity_sweep = (key, verify_all(ctx.conn, ctx.log, ctx.anchor, seen=cached[3]), *cached[2:])
    mem = verify_memory(ctx.memory) if ctx.memory is not None else None
    return ([mem] if mem else []) + list(cached[1])


def integrity(ctx) -> dict:
    anchor = Path(ctx.anchor.path)
    lines = anchor.read_text(encoding="utf-8").splitlines() if anchor.exists() else []
    return {"findings": integrity_findings(ctx, again=True),
            "anchor": {"path": str(anchor), "entries": len(lines),
                       "last_written": anchor.stat().st_mtime if anchor.exists() else None},
            "tasks": ctx.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]}


def measurement(ctx) -> dict:
    from .. import HARNESS_VERSION, TOOLSET_VERSION

    runs = ctx.config.resolve_state("runs")
    records = sorted(({"name": p.name, "bytes": p.stat().st_size, "modified": p.stat().st_mtime}
                      for p in runs.glob("*") if p.is_file()),
                     key=lambda r: -r["modified"])[:100] if runs.is_dir() else []
    inv = Path(__file__).resolve().parents[3] / "bench" / "inventory.py"
    inventory = None
    if inv.is_file():
        spec = importlib.util.spec_from_file_location("bucephalus_inventory", inv)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        inventory = mod.take(ctx.config.resolve_state(ctx.config.db_path))
    return {"harness_version": HARNESS_VERSION, "toolset_version": TOOLSET_VERSION,
            "profile": ctx.config.profile, "provenance": ctx.config.profile_provenance,
            "runs": records, "inventory": inventory}


def settings(ctx) -> dict:
    from ..config import LONG_FILES
    c = ctx.config
    return {"profile": c.profile,
            "backends": [{"name": n, "kind": b.cfg.kind, "model": b.cfg.model,
                          "tier": b.cfg.trust_tier, "window": b.cfg.budgeted_window, "billing": b.cfg.billing,
                          **({"login": s} if (s := b.login()) else {})}
                         for n, b in sorted(ctx.backends.items())],
            "limits": json.loads(c.limits.model_dump_json()),
            "autonomy": json.loads(c.autonomy.model_dump_json()),
            "mechanisms": json.loads(c.mechanisms.model_dump_json()),
            "long_files": {"mode": c.long_files, "choices": list(LONG_FILES)},
            "root": c.root, "state_dir": c.state_dir or c.root}


def logs(ctx, limit: int = 200) -> dict:
    rows = ctx.log.select("task_id, seq, type, created_at", "ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))
    return {"events": [{"task_id": r[0], "seq": r[1], "type": r[2], "at": r[3]} for r in rows],
            "now": time.time()}


def context_meter(ctx, task_id: str | None = None) -> dict:
    window = ctx.window_for("cloud")
    from ..config import fill_ratio

    ratio = fill_ratio(ctx.config, ctx)
    used = 0
    if task_id:
        r = ctx.log.last(task_id, "model.called")
        if r:
            used = int(r["payload"].get("est_input_tokens") or 0)
    return {"window": window, "fill_ratio": ratio, "ceiling": int(window * ratio),
            "used": used, "estimated": True}
