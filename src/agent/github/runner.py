from __future__ import annotations

import time

from ..gitmode import GitModeError
from ..security.origin import GITHUB
from ..kernel.asks import answers, ask, consume
from ..security.capabilities import render_preview
from .app import AppSetupError
from .client import Gh, Resp
from .intake import handle, listed
from .merge import merge
from .pr import pr_push, pr_state, task_repo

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
            client = self.ctx.config.github.policy.client(self.client, repo)
            r = client.api(f"repos/{repo}/events", hdr)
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
                    handle(self.ctx, client, event, f"ev-{ev['id']}", p)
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
            run_pending(self.ctx, self.client)
            sleep(self.once())


def run_pending(ctx, gh: Gh) -> list[dict]:
    from .. import schedule as sched
    from ..execute import loop
    from ..execute.tools import default_registry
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
                entry.update(_push(ctx, gh, task))
            else:
                aid = ask(ctx.conn, tid, "pr_push", {}, render_preview(default_registry().get("pr_push"), {}),
                          f"push bucephalus/{tid} and open a draft PR (github.mode is {policy.mode})", asker="harness")
                entry.update({"approval_id": aid, "notification": sched.notify_parked(ctx, tid, aid)})
        out.append(entry)
    for a in answers(ctx.conn, asker="harness", question="pr_push", origin=GITHUB):
        consume(ctx.conn, ctx.log, a, "approved" if a.approved else "denied")
        entry = {"task_id": a.task_id, "status": "approved" if a.approved else "denied"}
        if a.approved:
            entry.update(_push(ctx, gh, load_task(ctx.conn, a.task_id), a.by or local_user(ctx.config)))
        out.append(entry)
    for a in answers(ctx.conn, asker="harness", question="pr_merge", origin=GITHUB):
        consume(ctx.conn, ctx.log, a, "approved" if a.approved else "denied")
        entry = {"task_id": a.task_id, "status": "approved" if a.approved else "denied"}
        if a.approved:
            try:
                app_gh = policy.client(gh, task_repo(ctx.conn, a.task_id), a.task_id)
            except AppSetupError as e:
                entry["merge_refused"] = str(e)
            else:
                entry.update(merge(ctx, a.task_id, app_gh, a.args.get("url", ""), a.args.get("head", ""),
                                   a.by or local_user(ctx.config), auto=False))
        out.append(entry)
    return out


def _push(ctx, gh: Gh, task, by: str | None = None) -> dict:
    try:
        r = pr_push(ctx, task, gh, approved_by=by)
    except GitModeError as e:
        return {"push_refused": str(e)}
    return {"pushed": r["url"], "who": r["who"]}
