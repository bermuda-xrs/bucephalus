from __future__ import annotations


from ..kernel.tasks import load_task
from .rewind import list_checkpoints
from .shadow import ShadowRepo, ShadowUnavailable

MAX_DIFF_CHARS = 50000


def task_diffs(ctx, task_id: str, step: int | None = None) -> list[dict]:
    task = load_task(ctx.conn, task_id)
    cps = [c for c in list_checkpoints(ctx, task_id) if c.get("sha")]
    if not cps:
        return []
    repo = ShadowRepo.for_task(ctx, task)
    try:
        now = repo.snapshot()
        out = []
        for i, c in enumerate(cps):
            if step is not None and c["step"] != step:
                continue
            after = cps[i + 1]["sha"] if i + 1 < len(cps) else now
            text = repo.diff(c["sha"], after)
            out.append({"step": c["step"], "tools": _calls(ctx, task_id, c, cps[i + 1] if i + 1 < len(cps) else None),
                        "files": repo.changed(c["sha"], after), "diff": text[:MAX_DIFF_CHARS],
                        "truncated": len(text) > MAX_DIFF_CHARS})
        return out
    except ShadowUnavailable:
        return []


def _calls(ctx, task_id: str, cp: dict, following: dict | None) -> list[str]:
    # each run counts its steps from 0 again, so the place in the record tells the runs apart
    return [e["payload"]["preview"] for e in ctx.log.events(task_id, "tool.intent", since_seq=cp["event"])
            if e["payload"].get("step") == cp["step"] and (following is None or e["seq"] < following["event"])]
