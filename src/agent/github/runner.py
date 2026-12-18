from __future__ import annotations

import json
import time

from ..gitmode import GitModeError
from ..security.origin import GITHUB
from .client import Resp
from .intake import handle, listed
from .pr import pr_push, pr_state

POLL_EVENTS = {"IssuesEvent": "issues", "IssueCommentEvent": "issue_comment",
               "PullRequestReviewEvent": "pull_request_review",
               "PullRequestReviewCommentEvent": "pull_request_review_comment"}


class Poller:
    def __init__(self, ctx, client):
        self.ctx, self.client = ctx, client
        self.etag: dict[str, str] = {}
        self.modified: dict[str, str] = {}
        self.strikes = 0

    def once(self) -> float:
        delay = float(self.ctx.config.github.poll_interval_s)
        for repo in listed(self.ctx.conn, "repo"):
            hdr = {k: v for k, v in (("If-None-Match", self.etag.get(repo)),
                                     ("If-Modified-Since", self.modified.get(repo))) if v}
            r = self.client.api(f"repos/{repo}/events", hdr)
            if r.status in (403, 429):
                self.strikes += 1
                return max(delay, self._backoff(r))
            delay = max(delay, float(r.headers.get("x-poll-interval") or 0))
            if r.status != 200 or not isinstance(r.data, list):
                continue
            self.strikes = 0
            self.etag[repo], self.modified[repo] = r.headers.get("etag", ""), r.headers.get("last-modified", "")
            for ev in reversed(r.data):
                event = POLL_EVENTS.get(ev.get("type"))
                if event and str(ev.get("id", "")).isdigit():
                    p = {**(ev.get("payload") or {}), "sender": ev.get("actor") or {},
                         "repository": {"full_name": (ev.get("repo") or {}).get("name", "")}}
                    handle(self.ctx, self.client, event, f"ev-{ev['id']}", p)
        return delay

    def _backoff(self, r: Resp) -> float:
        h = r.headers
        if str(h.get("retry-after", "")).isdigit():
            return float(h["retry-after"])
        if h.get("x-ratelimit-remaining") == "0" and str(h.get("x-ratelimit-reset", "")).isdigit():
            return max(1.0, int(h["x-ratelimit-reset"]) - time.time())
        return min(3600.0, 60.0 * 2 ** min(self.strikes, 6))

    def run(self, sleep=time.sleep) -> None:  # pragma: no cover - a loop around once()
        while True:
            run_pending(self.ctx)
            sleep(self.once())


def _push_tool():
    from ..execute.tools import default_registry

    return default_registry().get("pr_push")


def run_pending(ctx) -> list[dict]:
    from .. import schedule as sched
    from ..execute import loop
    from ..kernel.tasks import load_task
    from ..plan import planner
    from ..who import local_user

    policy, out = ctx.config.github.policy, []
    for (tid,) in ctx.conn.execute("SELECT id FROM tasks WHERE origin=? AND status='pending' ORDER BY created_at, id",
                                   (GITHUB,)).fetchall():
        task = load_task(ctx.conn, tid)
        if policy.plan_first and ctx.approved_plan(task) is None:
            if not ctx.conn.execute("SELECT 1 FROM events WHERE task_id=? AND type='github.plan_drafted'", (tid,)).fetchone():
                planner.draft_plan(ctx, task)
                ctx.log.append(tid, "github.plan_drafted", {})
                out.append({"task_id": tid, "status": "plan_waiting"})
            continue
        r = loop.run_task(ctx, tid)
        entry = {"task_id": tid, "status": r.status}
        if r.status == "paused" and r.approval_id:
            entry["notification"] = sched.notify_parked(ctx, tid, r.approval_id)
        elif r.status == "done" and pr_state(ctx.conn, tid).committed:
            if not policy.push_asks:
                entry.update(_push(ctx, task))
            else:
                aid = ctx.request_approval(task, _push_tool(), {}, f"push bucephalus/{tid} and open a draft PR "
                                           f"(github.mode is {policy.mode})", step=0)
                entry.update({"approval_id": aid, "notification": sched.notify_parked(ctx, tid, aid)})
        out.append(entry)
    for aid, tid, status in ctx.conn.execute(
            "SELECT a.id, a.task_id, a.status FROM approvals a JOIN tasks t ON t.id=a.task_id WHERE t.origin=? "
            "AND a.tool='pr_push' AND a.status IN ('approved','denied') AND a.consumed_at IS NULL", (GITHUB,)).fetchall():
        ctx.conn.execute("UPDATE approvals SET consumed_at=? WHERE id=?", (time.time(), aid))
        ctx.conn.commit()
        entry = {"task_id": tid, "status": status}
        if status == "approved":
            row = ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='human.approved' AND "
                                   "json_extract(payload_json,'$.approval_id')=?", (tid, aid)).fetchone()
            by = json.loads(row[0]).get("by") if row else local_user(ctx.config)
            entry.update(_push(ctx, load_task(ctx.conn, tid), by))
        out.append(entry)
    return out


def _push(ctx, task, by: str | None = None) -> dict:
    try:
        r = pr_push(ctx, task, approved_by=by)
    except GitModeError as e:
        return {"push_refused": str(e)}
    return {"pushed": r["url"], "who": r["who"]}
