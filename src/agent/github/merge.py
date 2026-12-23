from __future__ import annotations

import json
import time
from dataclasses import dataclass

from ..kernel.asks import ask, withdraw
from .client import GitHubUnreachable, ours, pr_view, read_pages
from .intake import has_write, listed
from ..kernel.events import EventLog
from ..retries import notice
from .pr import pr_state

PASSED = frozenset({"pass", "skipping"})
MERGEABLE = frozenset({"CLEAN", "HAS_HOOKS"})
GUARDED = ".github/"
VIEW = "headRefOid,isDraft,mergeStateStatus,changedFiles,isCrossRepository"
NOT_OURS = "the pull request comes from another repository, so it is not ours"
SETTLE_S, SETTLE_STEP_S = 60, 5


@dataclass(frozen=True)
class Gate:
    head: str
    blocks: tuple[str, ...]
    ours: bool = True


def _json(gh, *args: str):
    try:
        return json.loads(gh.run(*args).stdout or "null")
    except ValueError:
        return None


def _settled(gh, url: str) -> dict:
    view, waited = pr_view(gh, url, VIEW), 0
    while view.get("mergeStateStatus") == "UNKNOWN" and waited < SETTLE_S:
        time.sleep(SETTLE_STEP_S)
        waited += SETTLE_STEP_S
        view = pr_view(gh, url, VIEW)
    return view


def _changed(gh, repo: str, url: str) -> tuple[list[str], int]:
    pages = read_pages(gh, f"repos/{repo}/pulls/{url.rstrip('/').rsplit('/', 1)[-1]}/files?per_page=100")
    files = [f for r in pages if r.status == 200 and isinstance(r.data, list) for f in r.data if isinstance(f, dict)]
    known = [f for f in files if f.get("filename") and (f.get("status") != "renamed" or f.get("previous_filename"))]
    return [str(p) for f in known for p in (f["filename"], f.get("previous_filename")) if p], len(known)


def _actor(conn, task_id: str) -> tuple[str, str]:
    row = EventLog(conn).first(task_id, "github.event")
    p = row["payload"] if row else {}
    return str(p.get("actor") or "").lower(), str(p.get("repo") or "")


def judged(conn, task_id: str) -> bool:
    row = EventLog(conn).last(task_id, "verify.passed", "verify.failed", match={"verifier": "judge"})
    return row is not None and row["type"] == "verify.passed"


def gate(ctx, task_id: str, gh, url: str) -> Gate:
    view, blocks = _settled(gh, url), []
    pushed = pr_state(ctx.conn, task_id).head
    if not pushed or view.get("headRefOid") != pushed:
        blocks.append("the PR head is not the commit Bucephalus pushed")
    runs = _json(gh, "pr", "checks", url, "--required", "--json", "name,bucket") or _json(
        gh, "pr", "checks", url, "--json", "name,bucket")
    if not isinstance(runs, list) or not runs or any(c.get("bucket") not in PASSED for c in runs):
        blocks.append("a required check has not passed")
    if EventLog(ctx.conn).has(task_id, "github.repair"):
        blocks.append("a repair round changed this PR after review or a failed check; a human decides the merge")
    if not judged(ctx.conn, task_id):
        blocks.append("the judge has not passed this task")
    actor, repo = _actor(ctx.conn, task_id)
    files, n = _changed(gh, repo, url)
    if not view or view.get("changedFiles") != n:
        blocks.append("GitHub did not list every changed file")
    if any(p.replace("\\", "/").lower().startswith(GUARDED) for p in files):
        blocks.append(f"the diff touches {GUARDED}")
    state = view.get("mergeStateStatus")
    if state not in MERGEABLE and state != "DRAFT":
        blocks.append(f"branch protection does not allow the merge ({state or 'unknown'})")
    if not actor or actor not in listed(ctx.conn, "merge"):
        blocks.append(f"{actor or 'the triggering human'} is not on the merge list")
    else:
        try:
            if not has_write(gh, repo, actor):
                blocks.append(f"{actor} has no write access to {repo} now")
        except GitHubUnreachable as e:
            blocks.append(str(e))
    return Gate(str(view.get("headRefOid") or ""), tuple(blocks), ours=not view or ours(view))


def merge(ctx, task_id: str, gh, url: str, head: str, by: str, auto: bool) -> dict:
    view = pr_view(gh, url, VIEW)
    if not view:
        raise GitHubUnreachable(f"{url} could not be read")
    refused = None
    if not ours(view):
        refused = NOT_OURS
    elif not head or view.get("headRefOid") != head:
        refused = "the PR head moved since it was checked"
    elif view.get("isDraft") and gh.run("pr", "ready", url).returncode != 0:
        refused = "gh pr ready failed"
    elif auto and (state := _settled(gh, url).get("mergeStateStatus")) not in MERGEABLE:
        refused = f"branch protection does not allow the merge ({state or 'unknown'})"
    else:
        r = gh.run("pr", "merge", url, "--squash", "--match-head-commit", head)
        if r.returncode != 0:
            refused = f"gh pr merge failed: {(r.stderr or r.stdout).strip()[:300]}"
    if refused:
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "head": head, "why": refused})
        return {"merge_refused": refused}
    ctx.log.append(task_id, "pr.merged", {"url": url, "head": head, "by": by, "auto": auto})
    return {"merged": url}


def after_checks(ctx, task_id: str, gh) -> dict:
    from .. import schedule as sched

    setting = ctx.config.github.policy.merge
    url = pr_state(ctx.conn, task_id).url
    if setting == "never" or url is None:
        return {"merge": "never"} if setting == "never" else {"merge": "no pull request"}
    g = gate(ctx, task_id, gh, url)
    if not g.ours:
        withdraw(ctx.conn, task_id, "pr_merge", ("pending", "approved"))
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "head": g.head, "why": NOT_OURS})
        notice(ctx, task_id, "github.trouble", {"url": url, "text": f"{url} is not merged: {NOT_OURS}"})
        return {"merge": NOT_OURS}
    blocks = list(g.blocks) if setting == "when-green" else ["github.merge is ask"]
    if not blocks:
        actor = _actor(ctx.conn, task_id)[0]
        try:
            out = merge(ctx, task_id, gh, url, g.head, f"auto (setting github.merge, actor {actor})", auto=True)
        except GitHubUnreachable as e:
            out = {"merge_refused": str(e)}
        if "merged" in out:
            return out
        blocks = [out["merge_refused"]]
    withdraw(ctx.conn, task_id, "pr_merge")
    preview = f"merge {url} at {g.head[:12] or '?'} (squash, no admin bypass)"
    aid = ask(ctx.conn, task_id, "pr_merge", {"url": url, "head": g.head}, preview,
              "not merged by itself: " + "; ".join(blocks), asker="harness")
    ctx.log.append(task_id, "pr.merge_asked", {"url": url, "head": g.head, "blocks": blocks})
    return {"approval_id": aid, "blocks": blocks, "notification": sched.notify_parked(ctx, task_id, aid)}
