from __future__ import annotations

import threading
import time
import uuid

from ..gitmode import GitModeError
from .client import read_pages
from .notify import insert, plain

FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure"})


def check_runs(client, path: str) -> tuple[list[dict], bool]:
    try:
        pages = read_pages(client, path)
    except (GitModeError, OSError):
        return [], False
    data = [r.data if r.status == 200 and isinstance(r.data, dict) else {} for r in pages]
    runs = [c for d in data for c in d.get("check_runs") or [] if isinstance(c, dict)]
    total = data[0].get("total_count")
    return runs, all("check_runs" in d for d in data) and not pages[-1].more and len(runs) >= (total or 0)


def watch(ctx, task_id: str, branch: str, client, sleep=time.sleep, clock=time.monotonic) -> dict:
    cfg = ctx.config.github
    deadline = clock() + cfg.check_timeout_s
    while True:
        runs, whole = check_runs(client, f"repos/{{owner}}/{{repo}}/commits/{branch}/check-runs")
        done = whole and bool(runs) and all(c.get("status") == "completed" for c in runs)
        if done or clock() > deadline:
            bad = sorted(plain(c.get("name", "?"), 80) for c in runs if c.get("conclusion") in FAILED)
            result = ("failed" if bad else "passed") if done else "timed out"
            detail = {"branch": branch, "result": result, "failed": bad, "checks": len(runs)}
            ctx.log.append(task_id, "github.checks", detail)
            insert(ctx, "n_" + uuid.uuid4().hex[:12], "github.checks", detail, time.time(), task_id)
            return detail
        sleep(cfg.check_interval_s)


def _watch_then_merge(ctx, task_id: str, branch: str, client, sleep) -> None:
    from . import merge

    watch(ctx, task_id, branch, client, sleep)
    merge.after_checks(ctx, task_id, client)


def start_watcher(ctx, task_id: str, branch: str, client, sleep=time.sleep) -> threading.Thread:
    t = threading.Thread(target=_watch_then_merge, args=(ctx, task_id, branch, client, sleep), daemon=True,
                         name=f"bucephalus-checks-{task_id}")
    t.start()
    return t
