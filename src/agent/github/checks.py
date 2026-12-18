from __future__ import annotations

import threading
import time
import uuid

from .notify import insert, plain

FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure"})


def watch(ctx, task_id: str, branch: str, client, sleep=time.sleep, clock=time.monotonic) -> dict:
    cfg = ctx.config.github
    deadline = clock() + cfg.check_timeout_s
    while True:
        r = client.api(f"repos/{{owner}}/{{repo}}/commits/{branch}/check-runs")
        runs = (r.data or {}).get("check_runs") or [] if r.status == 200 and isinstance(r.data, dict) else []
        done = bool(runs) and all(c.get("status") == "completed" for c in runs)
        if done or clock() > deadline:
            bad = sorted(plain(c.get("name", "?"), 80) for c in runs if c.get("conclusion") in FAILED)
            result = ("failed" if bad else "passed") if done else "timed out"
            detail = {"branch": branch, "result": result, "failed": bad, "checks": len(runs)}
            ctx.log.append(task_id, "github.checks", detail)
            insert(ctx, "n_" + uuid.uuid4().hex[:12], "github.checks", detail, time.time(), task_id)
            return detail
        sleep(cfg.check_interval_s)


def start_watcher(ctx, task_id: str, branch: str, client, sleep=time.sleep) -> threading.Thread:
    t = threading.Thread(target=watch, args=(ctx, task_id, branch, client, sleep), daemon=True,
                         name=f"bucephalus-checks-{task_id}")
    t.start()
    return t
