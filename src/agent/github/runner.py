from __future__ import annotations

import logging
import subprocess
import threading
import time
from concurrent.futures import Future, wait
from email.utils import parsedate_to_datetime

from ..gitmode import GitModeError
from ..security.origin import GITHUB
from ..kernel.asks import answers, ask, consume, to_resume, unusable
from ..security.capabilities import render_preview
from .app import AppSetupError
from ..kernel.events import NOT_A_PART
from ..kernel.receipts import WAIT_S, execute_once, idempotency_key
from ..kernel.integrity import IntegrityError
from ..kernel.tasks import SUPERSEDED
from ..kernel.types import TaskStatus
from ..retries import WHY, begin, failed_before, notice
from ..runlock import RunLockBusy, task_lock
from .client import Gh, GitHubUnreachable, Resp, limited, read_pages
from .intake import epoch, grown, handle, listed, start_kept
from .merge import base_of, merge
from .notify import plain
from .pr import pr_push, pr_state, task_repo
from . import checks, repair

log = logging.getLogger("agent.github")
TOLD = frozenset({"crashed", "retry_limit", "already_done"})  # a retry is announced when it starts, and also when there is none
BY_A_PERSON = frozenset({"human requested", SUPERSEDED})
NO_PUSH = {"needs_replan": "its plan no longer fits the work, so it needs a new plan"}
FAILS = (GitHubUnreachable, AppSetupError, OSError, subprocess.SubprocessError)

POLL_EVENTS = {"IssuesEvent": "issues", "IssueCommentEvent": "issue_comment",
               "PullRequestReviewEvent": "pull_request_review",
               "PullRequestReviewCommentEvent": "pull_request_review_comment"}


class Waits:
    def __init__(self):
        self.strikes: dict[str, int] = {}
        self.until: dict[str, float] = {}

    def left(self, name: str) -> float:
        return self.until.get(name, 0.0) - time.time()

    def fail(self, name: str, after: float = 0.0) -> bool:
        n = self.strikes[name] = self.strikes.get(name, 0) + 1
        self.until[name] = time.time() + (after or grown(n))
        return n == 1

    def ok(self, name: str) -> None:
        self.strikes.pop(name, None)
        self.until.pop(name, None)


class Unread(GitHubUnreachable):
    def __init__(self, repo: str, r: Resp):
        said = "it asks us to slow down" if limited(r) else f"answer {r.status}" if r.status else r.error or "no answer"
        super().__init__(f"the events of {repo} could not be read: {said}")
        h = r.headers
        self.after = 0.0
        if str(h.get("retry-after", "")).isdigit():
            self.after = float(h["retry-after"])
        elif h.get("x-ratelimit-remaining") == "0" and str(h.get("x-ratelimit-reset", "")).isdigit():
            self.after = max(1.0, int(h["x-ratelimit-reset"]) - time.time())


class Poller:
    def __init__(self, ctx, client, say=None):
        self.ctx, self.client, self.say = ctx, client, say
        self.etag: dict[str, str] = {}
        self.modified: dict[str, str] = {}
        self.waits = Waits()
        self.due = 0.0

    def once(self) -> float:
        delay, blocked = float(self.ctx.config.github.poll_interval_s), []
        repos = listed(self.ctx.conn, "repo")
        for repo in repos:
            if self.waits.left(repo) <= 0:
                try:
                    delay = max(delay, self._poll(repo))
                    self.waits.ok(repo)
                    continue
                except Exception as e:  # noqa: BLE001
                    self._trouble(repo, f"GitHub is not read for {repo}", e)
            blocked.append(self.waits.left(repo))
        return max(delay, min(blocked)) if blocked and len(blocked) == len(repos) else delay

    def _poll(self, repo: str) -> float:
        hdr = {k: v for k, v in (("If-None-Match", self.etag.get(repo)),
                                 ("If-Modified-Since", self.modified.get(repo))) if v}
        client = self.ctx.config.github.policy.client(self.client, repo)
        first, *rest = read_pages(client, f"repos/{repo}/events?per_page=100", hdr)
        wait = float(first.headers.get("x-poll-interval") or 0)
        if first.status == 304:
            return wait
        for r in (first, *rest):
            if r.status != 200 or not isinstance(r.data, list):
                raise Unread(repo, r)
        since = self._since(repo, first.headers.get("date"))
        handled = [self._event(client, repo, ev, since) for r in (*reversed(rest), first) for ev in reversed(r.data)]
        for seen, header in ((self.etag, "etag"), (self.modified, "last-modified")):
            seen[repo] = first.headers.get(header, "")
            if not all(handled):
                del seen[repo]
        return wait

    def _since(self, repo: str, date: str | None) -> int:
        conn = self.ctx.conn
        added = conn.execute("SELECT added_at FROM channel_allowlist WHERE channel='github:repo' AND sender=?",
                             (repo,)).fetchone()[0]
        # versions before "github:poll" recorded each polled event as ev-<id>, so polling goes on from the last one
        old = conn.execute("SELECT MAX(created_at) FROM webhook_deliveries WHERE hook='github' AND delivery_id LIKE 'ev-%'"
                           ).fetchone()[0]
        try:
            now = parsedate_to_datetime(date).timestamp() if date else time.time()
        except ValueError:
            now = time.time()
        conn.execute("INSERT OR IGNORE INTO webhook_deliveries(hook, delivery_id, created_at) VALUES ('github:poll',?,?)",
                     (repo, old if old and added <= old else now))
        start = conn.execute("SELECT created_at FROM webhook_deliveries WHERE hook='github:poll' AND delivery_id=?",
                             (repo,)).fetchone()[0]
        return int(max(start, added))

    def _event(self, client, repo: str, ev, since: int) -> bool:
        event = POLL_EVENTS.get(ev.get("type")) if isinstance(ev, dict) else None
        at = epoch(ev.get("created_at")) if event and str(ev.get("id", "")).isdigit() else None
        if at is None or at < since:
            return True
        name = f"ev-{ev['id']}"
        if self.waits.left(name) > 0:
            return False
        try:
            p = {**(ev.get("payload") or {}), "sender": ev.get("actor") or {},
                 "repository": {"full_name": (ev.get("repo") or {}).get("name", "")}}
            if event == "pull_request_review" and p.get("action") == "created":
                p["action"] = "submitted"
            out = handle(self.ctx, client, event, name, p, at=at)
        except Exception as e:  # noqa: BLE001
            self._trouble(name, f"An event of {repo} was not handled", e)
            return False
        self.waits.ok(name)
        return out["action"] != "busy"

    def _trouble(self, name: str, what: str, e: Exception) -> None:
        first = self.waits.fail(name, getattr(e, "after", 0.0))
        text = f"{what}: {plain(str(e) or type(e).__name__, 300)}. It is tried again, with growing waits"
        log.warning(text)
        if first:
            notice(self.ctx, None, "github.trouble", {"text": text})
            if self.say:
                self.say(text)

    def poll(self) -> float:
        left = self.due - time.time()
        if left <= 0:
            left = self.once()
            self.due = time.time() + left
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

    def step(self) -> float:
        if self.waits.left("tasks") <= 0:
            try:
                run_pending(self.ctx, self.client, self._isolated if repair.isolator(self.ctx) else None)
                self.waits.ok("tasks")
            except Exception as e:  # noqa: BLE001
                self._trouble("tasks", "The waiting GitHub tasks stopped", e)
        if self.waits.left("merges") <= 0:
            try:
                checks.pick_up(self.ctx, self.client)
                self.waits.ok("merges")
            except Exception as e:  # noqa: BLE001
                self._trouble("merges", "The checks of the open pull requests are not watched", e)
        return self.poll()

    def run(self, sleep=time.sleep) -> None:
        if self.say:
            repos = ", ".join(listed(self.ctx.conn, "repo"))
            self.say(f"polling {repos}; Ctrl+C to stop")
        while True:
            try:
                wait = self.step()
                self.waits.ok("loop")
            except Exception:  # noqa: BLE001
                log.exception("the GitHub loop failed; it goes on")
                self.waits.fail("loop")
                wait = self.waits.left("loop")
            sleep(wait)


def _to_run(ctx, hurry: bool) -> list[str]:
    out, limit = to_resume(ctx.conn, GITHUB), ctx.config.limits.max_retries
    # one that is "running" was left by a program that ended; if a program still runs it, the run lock refuses
    for tid, status in ctx.conn.execute("SELECT id, status FROM tasks WHERE origin=? AND (status IN ('pending', 'failed') "
                                        f"OR status='running' AND {NOT_A_PART}) ORDER BY created_at, id", (GITHUB,)).fetchall():
        if status == "failed":
            failed = repair.awaiting_retry(ctx.log, tid)
            n = len(ctx.log.events(tid, "retry.started", match={"what": "The task"})) + 1 if failed else 0
            if not failed or not hurry and n <= limit and failed["created_at"] + grown(n) > time.time():
                continue
        out.append(tid)
    return out


def _run_one(ctx, gh: Gh, iso, tid: str) -> dict | None:
    from .. import schedule as sched
    from ..execute import loop
    from ..kernel.tasks import load_task, set_status
    from ..plan import planner

    task = load_task(ctx.conn, tid)
    if task.status == TaskStatus.DONE:  # the console went on with it since the list was made
        return None
    if ctx.config.github.policy.plan_first and ctx.approved_plan(task) is None:
        with task_lock(ctx, tid):
            if load_task(ctx.conn, tid).status != task.status:
                return None
            if (retry := failed_before(ctx, task)) is not None:
                if not begin(ctx, task, retry):
                    return {"task_id": tid, "status": "retry_limit"}
                set_status(ctx.conn, ctx.log, task, TaskStatus.PENDING, "retry")
        if ctx.log.has(tid, "github.plan_drafted"):
            return None
        planner.draft_plan(ctx, task)
        ctx.log.append(tid, "github.plan_drafted", {})
        return {"task_id": tid, "status": "plan_waiting"}
    orphan = {"due": lambda: load_task(ctx.conn, tid).status == TaskStatus.RUNNING} if task.status == TaskStatus.RUNNING else {}
    r = loop.run_task(ctx, tid, **orphan)
    if r.status == "not_due":
        return None
    entry, task = {"task_id": tid, "status": r.status}, load_task(ctx.conn, tid)
    if r.status == "crashed":
        ctx.log.append(tid, "github.retry", {})
    elif r.status == "paused" and r.approval_id:
        entry["notification"] = sched.notify_parked(ctx, tid, r.approval_id)
    elif repair.round_open(ctx.log, tid) or (loop.is_done(r.status) and _has_work(ctx, task)):
        with task_lock(ctx, tid):
            entry.update(_finish(ctx, gh, task, r, iso))
    if why := _not_pushed(ctx, task, r, entry):
        notice(ctx, tid, "github.trouble", {"text": why})
    return entry


def _has_work(ctx, task) -> bool:
    return pr_state(ctx.conn, task.id).committed and not _empty(ctx, task)


def _empty(ctx, task) -> bool:
    # each run ends with a commit, also one that changed no file
    from ..gitmode import git, task_branch_where, toplevel

    if (row := ctx.log.first(task.id, "git.committed")) is None:
        return False
    top = toplevel(task_branch_where(ctx, task)[1])
    return top is not None and git(top, "diff", "--quiet", f"{row['payload']['sha']}^", f"refs/heads/bucephalus/{task.id}",
                                   check=False).returncode == 0


def _ready(ctx, task) -> None:
    # from now on a run writes this before the push, so a task from before this change is not pushed
    ctx.log.append(task.id, "github.ready", {"head": _head(ctx, task)})


def _close_push(ctx, tid: str, why: str) -> None:
    if ctx.log.has(tid, "github.ready") and "why" not in (ctx.log.last(tid, "github.ready")["payload"] or {}):
        ctx.log.append(tid, "github.ready", {"why": why})


def open_pushes(ctx) -> list[str]:
    # run ended, and nobody has pushed it, asked about it or refused it since
    out = []
    for (tid,) in ctx.log.select("DISTINCT task_id", "WHERE type='github.ready' AND task_id IN "
                                 "(SELECT id FROM tasks WHERE origin=? AND status='done') ORDER BY task_id", (GITHUB,)):
        try:
            if _unfinished_push(ctx, tid):
                out.append(tid)
        except Exception:  # noqa: BLE001 - one task that cannot be read does not hold the others
            log.exception("the push of %s could not be looked at", tid)
    return out


def _unfinished_push(ctx, tid: str) -> bool:
    from ..kernel.tasks import load_task

    row = ctx.log.last(tid, "github.ready")
    if row is None or "why" in (row["payload"] or {}):
        return False
    since = row["seq"]
    if ctx.log.has(tid, "pr.opened", "pr.pushed", since=since) or \
            ctx.log.has(tid, "approval.asked", since=since, match={"tool": "pr_push"}):
        return False
    task = load_task(ctx.conn, tid)
    head = _head(ctx, task)
    if not head:
        return False
    if repair.round_open(ctx.log, tid):
        return True
    return _has_work(ctx, task) and pr_state(ctx.conn, tid).head != head


def _final_answer(ctx, tid: str) -> str:
    row = ctx.conn.execute(
        "SELECT content FROM artifacts WHERE task_id=? AND kind='answer' "
        "AND json_extract(origin_json, '$.source')='final' ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (tid,),
    ).fetchone()
    return row[0] if row else ""


def _finish(ctx, gh: Gh, task, r, iso) -> dict:
    from ..execute import loop

    out = {}
    if loop.is_done(r.status) and (repair.round_open(ctx.log, task.id) or _has_work(ctx, task)):
        _ready(ctx, task)
    if repair.round_open(ctx.log, task.id):
        out.update(repair.finish_round(ctx, task, r, iso))
        if "committed" in out:
            out.update(_deliver(ctx, gh, task))
    elif loop.is_done(r.status) and _has_work(ctx, task):
        out.update(_deliver(ctx, gh, task))
    if out.get("push_refused"):
        _close_push(ctx, task.id, out["push_refused"])
    return out


def _pick_up_push(ctx, gh: Gh, iso, tid: str) -> dict | None:
    from ..execute.loop.outcome import TaskResult
    from ..kernel.tasks import load_task

    with task_lock(ctx, tid):
        if not _unfinished_push(ctx, tid):
            return None
        task = load_task(ctx.conn, tid)
        r = TaskResult(tid, "done", answer=_final_answer(ctx, tid))
        entry = {"task_id": tid, "status": "done", **_finish(ctx, gh, task, r, iso)}
        if why := _not_pushed(ctx, task, r, entry):
            notice(ctx, tid, "github.trouble", {"text": why})
        return entry


def _not_pushed(ctx, task, r, entry: dict) -> str | None:
    from ..execute.loop import is_done

    seen = ctx.log.first(task.id, "github.event")
    p = seen["payload"] if seen else {}
    name = f"{task.id} ({p.get('repo')}#{p.get('number')})"
    if refused := entry.get("push_refused"):
        return f"The push of {name} was refused: {refused}"
    if r.status in TOLD or "round" in entry or r.approval_id or r.status == "paused" and r.reason in BY_A_PERSON:
        return None
    if is_done(r.status):
        if "pushed" in entry or "approval_id" in entry:
            return None
        skipped = ctx.log.last(task.id, "git.skipped")
        why = f"its work could not be committed: {plain(skipped['payload']['why'])}" if skipped else \
            "it changed no file, so there is nothing to push. Read its answer in the console"
        return f"{name} is done, but {why}"
    how = "is paused" if task.status == TaskStatus.PAUSED else "ended without a push"
    text = f"{name} {how}: {NO_PUSH.get(r.status) or WHY.get(r.status) or plain(r.reason or r.status)}"
    if r.status == "budget_exhausted":
        text += (f" (${task.budget.usd:.2f} and {task.budget.seconds} seconds). To give such tasks more, raise "
                 "limits.channel_task_budget_usd or limits.channel_task_budget_seconds, then ask again on GitHub")
    return text + (f". What it did so far is on the branch bucephalus/{task.id}" if _has_work(ctx, task) else "")


def _broke(ctx, tid: str, e: Exception) -> dict:
    from ..kernel.tasks import load_task, set_status

    why, task = plain(str(e) or type(e).__name__, 300), load_task(ctx.conn, tid)
    log.warning("GitHub task %s: %s", tid, why)
    if isinstance(e, IntegrityError):
        text = f"{tid} was stopped and is not tried again: {why}"
    elif task.status == TaskStatus.PAUSED and tid not in to_resume(ctx.conn, GITHUB) or task.status == TaskStatus.DONE and not repair.round_open(ctx.log, tid):
        text = f"{tid} is {task.status.value}, but the step after it failed: {why}"
        if pr_state(ctx.conn, tid).offerable:
            text += f". Its pull request can be opened with: bucephalus pr {tid}"
        _close_push(ctx, tid, why)
    else:
        if task.status != TaskStatus.FAILED:
            ctx.log.append(tid, "task.crashed", {"error": why})
            set_status(ctx.conn, ctx.log, task, TaskStatus.FAILED, "crashed")
        ctx.log.append(tid, "github.retry", {})
        return {"task_id": tid, "status": "crashed", "error": why}
    notice(ctx, tid, "github.trouble", {"text": text})
    return {"task_id": tid, "status": task.status.value, "error": why}


def run_pending(ctx, gh: Gh, run_isolated: repair.RunIsolated | None = None,
                hurry: bool = False) -> list[dict]:
    from ..kernel.tasks import load_task
    from ..who import local_user

    policy, out = ctx.config.github.policy, start_kept(ctx, gh, hurry)
    iso = run_isolated if run_isolated is not None else repair.isolator(ctx)
    for tid in _to_run(ctx, hurry):
        try:
            entry = _run_one(ctx, gh, iso, tid)
        except RunLockBusy:
            continue
        except Exception as e:  # noqa: BLE001
            entry = _broke(ctx, tid, e)
        if entry is not None:
            out.append(entry)
    for tid in open_pushes(ctx):
        try:
            entry = _pick_up_push(ctx, gh, iso, tid)
        except RunLockBusy:
            continue
        except Exception as e:  # noqa: BLE001
            entry = _broke(ctx, tid, e)
        if entry is not None:
            out.append(entry)
    for a in answers(ctx.conn, asker="harness", question="pr_push", origin=GITHUB):
        entry = {"task_id": a.task_id, "status": "approved" if a.approved else "denied"}
        if a.approved:
            entry.update(_approved(ctx, a, "push", hurry, lambda: _push(
                ctx, gh, load_task(ctx.conn, a.task_id), a.by or local_user(ctx.config), asked_head=a.args.get("head") or "?")))
        else:
            consume(ctx.conn, a, "denied")
        out.append(entry)
    for a in answers(ctx.conn, asker="harness", question="pr_merge", origin=GITHUB):
        entry = {"task_id": a.task_id, "status": "approved" if a.approved else "denied"}
        if a.approved:
            entry.update(_approved(ctx, a, "merge", hurry, lambda: merge(
                ctx, a.task_id, policy.client(gh, task_repo(ctx.conn, a.task_id), a.task_id), a.args.get("url", ""),
                a.args.get("head", ""), a.by or local_user(ctx.config), auto=False, base=a.args.get("base"))))
        else:
            consume(ctx.conn, a, "denied")
        out.append(entry)
    return out


def _approved(ctx, a, what: str, hurry: bool, act) -> dict:
    if why := unusable(ctx.conn, a):
        if not consume(ctx.conn, a, "void"):
            return {}
        notice(ctx, a.task_id, "github.trouble", {
            "text": f"The approved {what} of bucephalus/{a.task_id} was not done: {why}. You are asked again"})
        return _ask_again(ctx, a, what, _recorded(ctx, a), f"the approved {what} was not done: {why}")
    tried = ctx.log.events(a.task_id, "retry.started", match={"approval_id": a.id})
    if tried and not hurry and (left := tried[-1]["created_at"] + grown(len(tried)) - time.time()) > 0:
        return {f"{what}_waits": round(left)}
    try:
        out = _once(ctx, a, what, act)
    except Exception as e:  # noqa: BLE001
        why = plain(str(e) or type(e).__name__, 300)
        n, limit = len(tried) + 1, ctx.config.limits.max_retries
        name = f"The approved {what} of bucephalus/{a.task_id}"
        if n > limit:
            if not consume(ctx.conn, a, "approved"):
                return {f"{what}_failed": why}
            text = f"{name} was not tried again: {why}. You are asked again; raise limits.max_retries to allow more retries"
            ctx.log.append(a.task_id, "retry.stopped", {"what": f"The approved {what}", "approval_id": a.id, "why": why, "text": text})
            notice(ctx, a.task_id, "github.trouble", {"text": text})
            return {f"{what}_failed": why, **_ask_again(ctx, a, what, a.args,
                                                        f"the approved {what} failed {n} time{'s' if n > 1 else ''}: {why}")}
        text = f"{name} is being tried again, retry {n} of {limit}, in {round(grown(n) / 60)} minutes: {why}. Your approval is kept"
        ctx.log.append(a.task_id, "retry.started", {"what": f"The approved {what}", "retry": n, "max": limit,
                                                    "approval_id": a.id, "why": why, "text": text})
        notice(ctx, a.task_id, "github.trouble", {"text": text})
        return {f"{what}_failed": why}
    if f"{what}_waits" in out:
        return out
    if consume(ctx.conn, a, "approved") and (why := out.get(f"{what}_refused")):
        notice(ctx, a.task_id, "github.trouble", {
            "text": f"The approved {what} of bucephalus/{a.task_id} was refused, and the approval is used up: {why}"})
    return out


def _ask_again(ctx, a, what: str, args: dict, why: str) -> dict:
    from .. import schedule as sched

    into = f" into {plain(args['base'])}" if args.get("base") else ""
    aid = ask(ctx.conn, a.task_id, a.question, args,
              f"{what} {args.get('url') or f'bucephalus/{a.task_id}'} at {str(args.get('head'))[:12]}{into}", why, asker="harness")
    return {"approval_id": aid, "notification": sched.notify_parked(ctx, a.task_id, aid)}


def _recorded(ctx, a) -> dict:
    from ..kernel.tasks import load_task

    if a.question == "pr_push":
        return {"head": _head(ctx, load_task(ctx.conn, a.task_id))}
    pr = pr_state(ctx.conn, a.task_id)
    base = base_of(ctx.conn, a.task_id)
    return {"url": pr.url, "head": pr.head, **({"base": base} if base else {})}


def _once(ctx, a, what: str, act) -> dict:
    key = idempotency_key(a.task_id, a.id, a.question, a.args)
    out = execute_once(ctx.conn, key, a.question, a.args, act)
    if not out.get("outcome_unknown"):
        return out
    since = ctx.conn.execute("SELECT created_at FROM receipts WHERE idempotency_key=?", (key,)).fetchone()
    if since and time.time() < since[0] + WAIT_S:
        return {f"{what}_waits": round(since[0] + WAIT_S - time.time())}
    return _ask_again(ctx, a, what, a.args, f"the approved {what} stopped before its result was recorded, so it may or may not "
                                            f"have happened; look at the branch on GitHub, then approve to {what} again")


def _deliver(ctx, gh: Gh, task) -> dict:
    from .. import schedule as sched
    from ..execute.tools import default_registry

    policy = ctx.config.github.policy
    out, why = {}, f"github.mode is {policy.mode}"
    if not policy.push_asks:
        try:
            return _push(ctx, gh, task)
        except FAILS as e:
            why = plain(str(e) or type(e).__name__, 300)
            out, why = {"push_failed": why}, f"the automatic push failed: {why}"
    aid = ask(ctx.conn, task.id, "pr_push", {"head": _head(ctx, task)}, render_preview(default_registry().get("pr_push"), {}),
              f"push bucephalus/{task.id} and open a draft PR ({why})", asker="harness")
    return {**out, "approval_id": aid, "notification": sched.notify_parked(ctx, task.id, aid)}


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
    except FAILS:
        raise
    except GitModeError as e:
        return {"push_refused": str(e)}
    return {"pushed": r["url"], "who": r["who"]}
