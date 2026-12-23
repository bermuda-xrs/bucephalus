from __future__ import annotations

import threading
import time
from concurrent.futures import Future, wait

from ..gitmode import GitModeError
from ..security.origin import GITHUB
from ..kernel.asks import answers, ask, consume
from ..security.capabilities import render_preview
from .app import AppSetupError
from .client import Gh, Resp
from .intake import handle, listed
from .merge import merge
from .pr import pr_push, pr_state, task_repo
from . import repair

POLL_EVENTS = {"IssuesEvent": "issues", "IssueCommentEvent": "issue_comment",
               "PullRequestReviewEvent": "pull_request_review",
               "PullRequestReviewCommentEvent": "pull_request_review_comment"}


class Poller:
    def __init__(self, ctx, client):
        self.ctx, self.client = ctx, client
        self.etag: dict[str, str] = {}
        self.modified: dict[str, str] = {}
        self.strikes = 0
        self.due = 0.0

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

    def poll(self) -> float:
        left = self.due - time.monotonic()
        if left <= 0:
            left = self.once()
            self.due = time.monotonic() + left
        return left

    def _isolated(self, where, argv, *, timeout_s: int):
        # only the isolated run leaves this thread; the database and the polling stay on it
        iso, job = repair.isolator(self.ctx), Future()

        def work() -> None:
            try:
                job.set_result(iso(where, argv, timeout_s=timeout_s))
            except BaseException as e:  # noqa: BLE001
                job.set_exception(e)

        threading.Thread(target=work, daemon=True).start()
        while not wait([job], timeout=self.poll()).done:
            pass
        return job.result()

    def run(self, sleep=time.sleep) -> None:
        while True:
            run_pending(self.ctx, self.client, self._isolated if repair.isolator(self.ctx) else None)
            sleep(self.poll())


def run_pending(ctx, gh: Gh, run_isolated: repair.RunIsolated | None = None) -> list[dict]:
    from .. import schedule as sched
    from ..execute import loop
    from ..kernel.tasks import load_task
    from ..plan import planner
    from ..who import local_user

    policy, out = ctx.config.github.policy, []
    iso = run_isolated if run_isolated is not None else repair.isolator(ctx)
    for (tid,) in ctx.conn.execute("SELECT id FROM tasks WHERE origin=? AND status='pending' ORDER BY created_at, id",
                                   (GITHUB,)).fetchall():
        task = load_task(ctx.conn, tid)
        if policy.plan_first and ctx.approved_plan(task) is None:
            if not ctx.log.has(tid, "github.plan_drafted"):
                planner.draft_plan(ctx, task)
                ctx.log.append(tid, "github.plan_drafted", {})
                out.append({"task_id": tid, "status": "plan_waiting"})
            continue
        r = loop.run_task(ctx, tid)
        entry = {"task_id": tid, "status": r.status}
        if r.status == "paused" and r.approval_id:
            entry["notification"] = sched.notify_parked(ctx, tid, r.approval_id)
        elif repair.round_open(ctx.log, tid):
            entry.update(repair.finish_round(ctx, task, r, iso))
            if "committed" in entry:
                entry.update(_deliver(ctx, gh, task))
        elif r.status == "done" and pr_state(ctx.conn, tid).committed:
            entry.update(_deliver(ctx, gh, task))
        out.append(entry)
    for a in answers(ctx.conn, asker="harness", question="pr_push", origin=GITHUB):
        consume(ctx.conn, ctx.log, a, "approved" if a.approved else "denied")
        entry = {"task_id": a.task_id, "status": "approved" if a.approved else "denied"}
        if a.approved:
            entry.update(_push(ctx, gh, load_task(ctx.conn, a.task_id), a.by or local_user(ctx.config),
                               asked_head=a.args.get("head") or "?"))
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


def _deliver(ctx, gh: Gh, task) -> dict:
    from .. import schedule as sched
    from ..execute.tools import default_registry

    policy = ctx.config.github.policy
    if not policy.push_asks:
        return _push(ctx, gh, task)
    aid = ask(ctx.conn, task.id, "pr_push", {"head": _head(ctx, task)}, render_preview(default_registry().get("pr_push"), {}),
              f"push bucephalus/{task.id} and open a draft PR (github.mode is {policy.mode})", asker="harness")
    return {"approval_id": aid, "notification": sched.notify_parked(ctx, task.id, aid)}


def _head(ctx, task) -> str:
    from ..gitmode import git, task_branch_where, toplevel

    top = toplevel(task_branch_where(ctx, task)[1])
    r = git(top, "rev-parse", "--verify", "-q", f"refs/heads/bucephalus/{task.id}", check=False) if top else None
    return r.stdout.strip() if r is not None and r.returncode == 0 else ""


def _push(ctx, gh: Gh, task, by: str | None = None, asked_head: str | None = None) -> dict:
    if asked_head is not None and asked_head != _head(ctx, task):
        return {"push_refused": f"bucephalus/{task.id} moved since the push was asked for; nothing was pushed"}
    try:
        r = pr_push(ctx, task, gh, approved_by=by)
    except GitModeError as e:
        return {"push_refused": str(e)}
    return {"pushed": r["url"], "who": r["who"]}
