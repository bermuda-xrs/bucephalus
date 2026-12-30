from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass

from ..kernel.asks import ask, withdraw
from .client import GitHubUnreachable, ours, pr_view, read_pages
from .intake import has_write, listed
from .notify import plain
from ..kernel.events import EventLog
from ..retries import notice
from ..security.origin import GITHUB
from .pr import pr_state
from .repair import round_open

PASSED = frozenset({"pass", "skipping"})
MERGEABLE = frozenset({"CLEAN", "HAS_HOOKS"})
DRAFT_OK = frozenset({"DRAFT", "BLOCKED"})
GUARDED = ".github/"
VIEW = "state,baseRefName,headRefOid,isDraft,mergeStateStatus,changedFiles,isCrossRepository"
QUEUE_VIEW = "query($url:URI!){resource(url:$url){...on PullRequest{isInMergeQueue autoMergeRequest{enabledAt}}}}"
NOT_OURS = "the pull request comes from another repository, so it is not ours"
CLOSED = "the pull request is closed"
NEVER = "github.merge is never"
QUEUED = "GitHub has queued it"
DROPPED = "GitHub's merge queue dropped it"
SETTLE_S, SETTLE_STEP_S = 60, 5
QUEUE_S = 300  # GitHub can take a moment to put a pull request into its queue


@dataclass(frozen=True)
class Gate:
    head: str
    blocks: tuple[str, ...]
    ours: bool = True
    base: str | None = None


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


def base_of(conn, task_id: str) -> str | None:
    log, url = EventLog(conn), {"url": pr_state(conn, task_id).url}
    row = log.last(task_id, "pr.opened", match=url) or log.last(task_id, "pr.pushed", match=url)
    return row["payload"].get("base") if row else None


def _retargeted(view: dict, base: str | None) -> str | None:
    now = view.get("baseRefName")
    return None if now == base else f"its target branch is now {plain(now or 'unknown')}, not {plain(base or 'the recorded one')}"


def _blocks(ctx, task_id: str, since: int = -1):
    row = ctx.log.last(task_id, "pr.merge_asked", since=since)
    return row["payload"].get("blocks") or () if row else ()


def _queued(ctx, task_id: str, since: int = -1) -> bool:
    return QUEUED in _blocks(ctx, task_id, since)


def _queue_dropped(gh, url: str) -> bool:
    try:
        r = gh.run("api", "graphql", "-f", "query=" + QUEUE_VIEW, "-f", "url=" + url)
        raw = json.loads(r.stdout or "null")
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0 or not isinstance(raw, dict) or raw.get("errors"):
        return False
    data = raw.get("data")
    res = data.get("resource") if isinstance(data, dict) else None
    return (isinstance(res, dict) and res.get("isInMergeQueue") is False
            and "autoMergeRequest" in res and res["autoMergeRequest"] is None)


def open_steps(ctx) -> list[str]:
    # pushed, and nobody has merged it, asked about it or found it closed since
    out = []
    for (tid,) in ctx.log.select("DISTINCT task_id", "WHERE type IN ('pr.opened', 'pr.pushed') AND task_id IN "
                                 "(SELECT id FROM tasks WHERE origin=?) ORDER BY task_id", (GITHUB,)):
        seq = ctx.log.last(tid, "pr.opened", "pr.pushed")["seq"]
        if not (round_open(ctx.log, tid) or ctx.log.has(tid, "pr.merged", since=seq)
                or not _queued(ctx, tid, seq) and (ctx.log.has(tid, "pr.merge_asked", since=seq)
                                                   or ctx.log.has(tid, "approval.asked", since=seq, match={"tool": "pr_merge"}))
                or any(ctx.log.has(tid, "pr.merge_refused", since=seq, match={"why": why}) for why in (NOT_OURS, CLOSED, NEVER))):
            out.append(tid)
    return out


def over(ctx, task_id: str, gh) -> dict | None:
    url = pr_state(ctx.conn, task_id).url
    view = pr_view(gh, url, VIEW) if url else {}
    if view.get("state") == "MERGED":
        return _found_merged(ctx, task_id, url, view)
    if view.get("state") == "CLOSED":
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "head": view.get("headRefOid"), "why": CLOSED})
        return {"merge": CLOSED}
    push = ctx.log.last(task_id, "pr.opened", "pr.pushed")
    since = push["seq"] if push else -1
    if _queued(ctx, task_id, since):
        age = time.time() - ctx.log.last(task_id, "pr.merge_asked")["created_at"]
        if url and view.get("state") == "OPEN" and age >= QUEUE_S and _queue_dropped(gh, url):
            return ask_person(ctx, task_id, url, pr_state(ctx.conn, task_id).head or "", base_of(ctx.conn, task_id), [DROPPED])
        return {"merge": "queued"}
    if DROPPED in _blocks(ctx, task_id, since):
        return {"merge": "asked"}
    return None


def _found_merged(ctx, task_id: str, url: str, view: dict) -> dict:
    ctx.log.append(task_id, "pr.merged", {"url": url, "head": view.get("headRefOid"), "by": "found merged on GitHub", "auto": False})
    return {"merged": url}


def gate(ctx, task_id: str, gh, url: str) -> Gate:
    view, blocks = _settled(gh, url), []
    pushed = pr_state(ctx.conn, task_id).head
    if not pushed or view.get("headRefOid") != pushed:
        blocks.append("the PR head is not the commit Bucephalus pushed")
    if why := _retargeted(view, base_of(ctx.conn, task_id)):
        blocks.append(why)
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
    if state not in MERGEABLE and not (view.get("isDraft") and state in DRAFT_OK):
        blocks.append(f"branch protection does not allow the merge ({state or 'unknown'})")
    if not actor or actor not in listed(ctx.conn, "merge"):
        blocks.append(f"{actor or 'the triggering human'} is not on the merge list")
    else:
        try:
            if not has_write(gh, repo, actor):
                blocks.append(f"{actor} has no write access to {repo} now")
        except GitHubUnreachable as e:
            blocks.append(str(e))
    return Gate(str(view.get("headRefOid") or ""), tuple(blocks), ours=not view or ours(view), base=view.get("baseRefName"))


def _merge_flag(gh, url: str) -> str:
    v = _json(gh, "repo", "view", url.split("/pull/")[0], "--json", "squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed")
    if not isinstance(v, dict):
        return "--squash"
    if v.get("squashMergeAllowed"):
        return "--squash"
    if v.get("mergeCommitAllowed"):
        return "--merge"
    if v.get("rebaseMergeAllowed"):
        return "--rebase"
    return "--squash"


def merge(ctx, task_id: str, gh, url: str, head: str, by: str, auto: bool, base: str | None = None) -> dict:
    view = pr_view(gh, url, VIEW)
    if not view:
        raise GitHubUnreachable(f"{url} could not be read")
    refused = None
    if not ours(view):
        refused = NOT_OURS
    elif not head or view.get("headRefOid") != head:
        refused = "the PR head moved since it was checked"
    elif view.get("state") == "MERGED":
        return _found_merged(ctx, task_id, url, view)
    elif view.get("state") == "CLOSED":
        refused = CLOSED
    elif why := _retargeted(view, base or base_of(ctx.conn, task_id)):
        refused = why
    elif view.get("isDraft") and gh.run("pr", "ready", url).returncode != 0:
        refused = "gh pr ready failed"
    elif auto and (state := _settled(gh, url).get("mergeStateStatus")) not in MERGEABLE:
        refused = f"branch protection does not allow the merge ({state or 'unknown'})"
    else:
        r = gh.run("pr", "merge", url, _merge_flag(gh, url), "--match-head-commit", head)
        if r.returncode != 0:
            refused = f"gh pr merge failed: {(r.stderr or r.stdout).strip()[:300]}"
    if refused:
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "head": head, "why": refused})
        return {"merge_refused": refused}
    again = pr_view(gh, url, VIEW)
    if again.get("state") == "OPEN":
        notice(ctx, task_id, "github.trouble", {"url": url, "text": f"{url} is not merged yet: {QUEUED}"})
        ctx.log.append(task_id, "pr.merge_asked", {"url": url, "head": head, "blocks": [QUEUED]})
        return {"queued": url}
    ctx.log.append(task_id, "pr.merged", {"url": url, "head": head, "by": by, "auto": auto})
    return {"merged": url}


def _old(ctx, task_id: str) -> list[str]:
    # a merge step can be taken up long after it was lost, when nobody expects this merge any more
    days = int((time.time() - ctx.log.last(task_id, "pr.opened", "pr.pushed")["created_at"]) // 86400)
    return [f"it was pushed {days} day{'s' if days > 1 else ''} ago"] if days else []


def after_checks(ctx, task_id: str, gh) -> dict:
    setting = ctx.config.github.policy.merge
    url = pr_state(ctx.conn, task_id).url
    if setting == "never":
        # recorded, so that a later change of the setting does not merge old pull requests
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "why": NEVER})
        return {"merge": "never"}
    if url is None:
        return {"merge": "no pull request"}
    if ended := over(ctx, task_id, gh):
        return ended
    g = gate(ctx, task_id, gh, url)
    if not g.ours:
        withdraw(ctx.conn, task_id, "pr_merge", ("pending", "approved"))
        ctx.log.append(task_id, "pr.merge_refused", {"url": url, "head": g.head, "why": NOT_OURS})
        notice(ctx, task_id, "github.trouble", {"url": url, "text": f"{url} is not merged: {NOT_OURS}"})
        return {"merge": NOT_OURS}
    blocks = [*g.blocks, *_old(ctx, task_id)] if setting == "when-green" else ["github.merge is ask"]
    if not blocks:
        actor = _actor(ctx.conn, task_id)[0]
        try:
            out = merge(ctx, task_id, gh, url, g.head, f"auto (setting github.merge, actor {actor})", auto=True)
        except GitHubUnreachable as e:
            out = {"merge_refused": str(e)}
        if "merged" in out or "queued" in out:
            return out
        blocks = [out["merge_refused"]]
    return ask_person(ctx, task_id, url, g.head, g.base, blocks, _merge_flag(gh, url).removeprefix("--"))


def ask_person(ctx, task_id: str, url: str, head: str, base: str | None, blocks: list[str],
               method: str = "squash") -> dict:
    from .. import schedule as sched

    withdraw(ctx.conn, task_id, "pr_merge")
    into = f" into {plain(base)}" if base else ""
    aid = ask(ctx.conn, task_id, "pr_merge", {"url": url, "head": head, **({"base": base} if base else {})},
              f"merge {url} at {head[:12] or '?'}{into} ({method}, no admin bypass)",
              "not merged by itself: " + "; ".join(blocks), asker="harness")
    ctx.log.append(task_id, "pr.merge_asked", {"url": url, "head": head, "blocks": blocks})
    return {"approval_id": aid, "blocks": blocks, "notification": sched.notify_parked(ctx, task_id, aid)}
