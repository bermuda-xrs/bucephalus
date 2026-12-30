from __future__ import annotations

import logging
import threading
import time
import uuid

from ..gitmode import GitModeError
from ..retries import notice, tell
from ..runlock import RunLock, RunLockBusy
from .client import read_pages
from .notify import insert, plain

log = logging.getLogger("agent.github")
FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure"})
STATUS_FAILED = frozenset({"failure", "error"})
EMPTY_WAIT_S = 300


def check_runs(client, path: str) -> tuple[list[dict], bool]:
    try:
        pages = read_pages(client, path)
    except (GitModeError, OSError):
        return [], False
    data = [r.data if r.status == 200 and isinstance(r.data, dict) else {} for r in pages]
    runs = [c for d in data for c in d.get("check_runs") or [] if isinstance(c, dict)]
    total = data[0].get("total_count")
    return runs, all("check_runs" in d for d in data) and not pages[-1].more and len(runs) >= (total or 0)


def _ended(runs: list[dict], whole: bool) -> bool:
    return whole and bool(runs) and all(c.get("status") == "completed" for c in runs)


def _runs(client, branch: str) -> tuple[list[dict], bool]:
    return check_runs(client, f"repos/{{owner}}/{{repo}}/commits/{branch}/check-runs")


def _commit_status(client, branch: str) -> tuple[list[dict], bool, bool, bool, bool]:
    try:
        r = client.api(f"repos/{{owner}}/{{repo}}/commits/{branch}/status")
    except (GitModeError, OSError):
        return [], False, False, False, False
    if r.status in (403, 404):
        return [], False, True, True, False
    if r.status != 200 or not isinstance(r.data, dict):
        return [], False, False, False, False
    statuses = [s for s in (r.data.get("statuses") or []) if isinstance(s, dict)]
    has = bool(statuses) or int(r.data.get("total_count") or 0) > 0
    pending = has and (r.data.get("state") == "pending" or any(s.get("state") == "pending" for s in statuses))
    return statuses, pending, True, False, has


def _picture(client, branch: str) -> tuple[list[dict], list[dict], bool, bool]:
    runs, run_ok = _runs(client, branch)
    statuses, pending, st_ok, skip, has = _commit_status(client, branch)
    if not run_ok or not st_ok:
        return runs, statuses, False, False
    empty = not runs and (skip or not has)
    ended = (not empty) and all(c.get("status") == "completed" for c in runs) and (skip or not pending)
    return runs, statuses, ended, empty


def watch(ctx, task_id: str, branch: str, client, sleep=time.sleep, clock=time.monotonic) -> dict:
    cfg = ctx.config.github
    start = clock()
    deadline = start + cfg.check_timeout_s
    while True:
        runs, statuses, done, empty = _picture(client, branch)
        now = clock()
        if empty and now - start >= EMPTY_WAIT_S:
            done = True
        if done or now > deadline:
            bad = sorted([plain(c.get("name", "?"), 80) for c in runs if c.get("conclusion") in FAILED]
                         + [plain(s.get("context", "?"), 80) for s in statuses if s.get("state") in STATUS_FAILED])
            result = ("failed" if bad else "passed") if done else "timed out"
            detail = {"branch": branch, "result": result, "failed": bad, "checks": len(runs)}
            ctx.log.append(task_id, "github.checks", detail)
            insert(ctx, "n_" + uuid.uuid4().hex[:12], "github.checks", detail, time.time(), task_id)
            return detail
        sleep(cfg.check_interval_s)


def merge_step(ctx, task_id: str, branch: str, client, sleep=time.sleep, wait: bool = True, again: bool = False) -> dict:
    from . import merge

    push = ctx.log.last(task_id, "pr.opened", "pr.pushed")
    seq, head = (push["seq"], str(push["payload"].get("head") or "")) if push else (-1, "")
    lock = RunLock(ctx.config.resolve_state("tasklocks") / f"{task_id}.{head[:12]}.checks.lock", label="checks")
    with lock:  # a push has one watcher, whichever program started it
        if again and task_id not in merge.open_steps(ctx):
            return {"merge": "already decided"}
        if again and ctx.config.github.policy.merge == "never":
            return merge.after_checks(ctx, task_id, client)
        while True:
            try:
                if again and (over := merge.over(ctx, task_id, client)):
                    return over
                if again and wait:
                    notice(ctx, task_id, "github.trouble", {"text": (
                        f"The merge step of {branch} is taken up again: the program stopped before the merge was decided")})
                    again = False
                if not ctx.log.has(task_id, "github.checks", since=seq):
                    if not wait and not _picture(client, branch)[2]:
                        return {"checks": "still running"}
                    watch(ctx, task_id, branch, client, sleep)
                if pr_head(ctx, task_id) != head:
                    return {"merge": "a newer push took over"}
                return merge.after_checks(ctx, task_id, client)
            except Exception as e:  # noqa: BLE001
                out = _failed(ctx, task_id, branch, seq, head, str(e) or type(e).__name__)
            if out or not wait:
                return out or {"merge": "not decided yet"}
            sleep(_wait_s(ctx, task_id, seq))


def pr_head(ctx, task_id: str) -> str:
    from .pr import pr_state

    return pr_state(ctx.conn, task_id).head or ""


def _tries(ctx, task_id: str, seq: int) -> int:
    return len(ctx.log.events(task_id, "retry.started", since_seq=seq, match={"what": _what(task_id)}))


def _what(task_id: str) -> str:
    return f"The merge step of bucephalus/{task_id}"


def _wait_s(ctx, task_id: str, seq: int) -> float:
    from .intake import grown

    return grown(_tries(ctx, task_id, seq))


def _failed(ctx, task_id: str, branch: str, seq: int, head: str, why: str) -> dict | None:
    from . import merge
    from .pr import pr_state

    n, why = _tries(ctx, task_id, seq) + 1, plain(why, 300)
    stopped = n > ctx.config.limits.max_retries
    tell(ctx, task_id, _what(task_id), n, why, stopped=stopped)
    if not stopped:
        return None
    return merge.ask_person(ctx, task_id, pr_state(ctx.conn, task_id).url or "", head, merge.base_of(ctx.conn, task_id),
                            [f"the merge step failed {n} time{'s' if n > 1 else ''}: {why}"])


def _follow(ctx, task_id: str, branch: str, client, sleep, again: bool) -> None:
    try:
        merge_step(ctx, task_id, branch, client, sleep, again=again)
    except RunLockBusy:
        return
    except Exception:  # noqa: BLE001 - the next look finds that nothing was decided, and starts it again
        log.exception("the merge step of %s stopped", task_id)


def _name(ctx, task_id: str) -> str:
    return f"bucephalus-checks-{task_id}-{pr_head(ctx, task_id)[:12]}"


def start_watcher(ctx, task_id: str, branch: str, client, sleep=time.sleep, again: bool = False) -> threading.Thread:
    t = threading.Thread(target=_follow, args=(ctx, task_id, branch, client, sleep, again), daemon=True, name=_name(ctx, task_id))
    t.start()
    return t


def _client(ctx, gh, task_id: str):
    from .pr import task_repo

    repo = task_repo(ctx.conn, task_id)
    return ctx.config.github.policy.client(gh, repo, task_id).named(repo)


def pick_up(ctx, gh) -> None:
    from . import merge

    live = {t.name for t in threading.enumerate()}
    for tid in merge.open_steps(ctx):
        if _name(ctx, tid) not in live:
            start_watcher(ctx, tid, f"bucephalus/{tid}", _client(ctx, gh, tid), again=True)


def look(ctx, gh) -> list[dict]:
    from . import merge

    out = []
    for tid in merge.open_steps(ctx):
        try:
            r = merge_step(ctx, tid, f"bucephalus/{tid}", _client(ctx, gh, tid), wait=False, again=True)
        except RunLockBusy:
            r = {"checks": "still running"}
        if r.get("checks"):
            r["next"] = "the merge is decided by `bucephalus github poll`, or by this command when the checks have ended"
        out.append({"task_id": tid, **r})
    return out
