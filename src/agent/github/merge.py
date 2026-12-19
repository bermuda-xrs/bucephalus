from __future__ import annotations

import json
from dataclasses import dataclass

from ..kernel.asks import ask, withdraw
from .intake import has_write, listed
from .pr import pr_state

PASSED = frozenset({"pass", "skipping"})
MERGEABLE = frozenset({"CLEAN", "HAS_HOOKS"})
GUARDED = ".github/"
VIEW = "headRefOid,isDraft,mergeStateStatus,changedFiles,files"


@dataclass(frozen=True)
class Gate:
    head: str
    blocks: tuple[str, ...]


def _json(gh, *args: str):
    try:
        return json.loads(gh.run(*args).stdout or "null")
    except ValueError:
        return None


def _view(gh, url: str) -> dict:
    v = _json(gh, "pr", "view", url, "--json", VIEW)
    return v if isinstance(v, dict) else {}


def _actor(conn, task_id: str) -> tuple[str, str]:
    row = conn.execute("SELECT json_extract(payload_json, '$.actor'), json_extract(payload_json, '$.repo') FROM events "
                       "WHERE task_id=? AND type='github.event' ORDER BY seq LIMIT 1", (task_id,)).fetchone()
    return (str(row[0] or "").lower(), str(row[1] or "")) if row else ("", "")


def judged(conn, task_id: str) -> bool:
    row = conn.execute("SELECT type FROM events WHERE task_id=? AND type IN ('verify.passed', 'verify.failed') "
                       "AND json_extract(payload_json, '$.verifier')='judge' ORDER BY seq DESC LIMIT 1",
                       (task_id,)).fetchone()
    return row is not None and row[0] == "verify.passed"


def gate(ctx, task_id: str, gh, url: str) -> Gate:
    view, blocks = _view(gh, url), []
    pushed = pr_state(ctx.conn, task_id).head
    if not pushed or view.get("headRefOid") != pushed:
        blocks.append("the PR head is not the commit Bucephalus pushed")
    runs = _json(gh, "pr", "checks", url, "--required", "--json", "name,bucket") or _json(
        gh, "pr", "checks", url, "--json", "name,bucket")
    if not isinstance(runs, list) or not runs or any(c.get("bucket") not in PASSED for c in runs):
        blocks.append("a required check has not passed")
    if not judged(ctx.conn, task_id):
        blocks.append("the judge has not passed this task")
    files = [str(f.get("path", "")) for f in view.get("files") or []]
    if not view or view.get("changedFiles") != len(files):
        blocks.append("GitHub did not list every changed file")
    if any(p.replace("\\", "/").lower().startswith(GUARDED) for p in files):
        blocks.append(f"the diff touches {GUARDED}")
    state = view.get("mergeStateStatus")
    if state not in MERGEABLE and state != "DRAFT":
        blocks.append(f"branch protection does not allow the merge ({state or 'unknown'})")
    actor, repo = _actor(ctx.conn, task_id)
    if not actor or actor not in listed(ctx.conn, "merge"):
        blocks.append(f"{actor or 'the triggering human'} is not on the merge list")
    elif not has_write(gh, repo, actor):
        blocks.append(f"{actor} has no write access to {repo} now")
    return Gate(str(view.get("headRefOid") or ""), tuple(blocks))


def merge(ctx, task_id: str, gh, url: str, head: str, by: str, auto: bool) -> dict:
    view = _view(gh, url)
    refused = None
    if not head or view.get("headRefOid") != head:
        refused = "the PR head moved since it was checked"
    elif view.get("isDraft") and gh.run("pr", "ready", url).returncode != 0:
        refused = "gh pr ready failed"
    elif auto and (state := _view(gh, url).get("mergeStateStatus")) not in MERGEABLE:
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
    blocks = list(g.blocks) if setting == "when-green" else ["github.merge is ask"]
    if not blocks:
        actor = _actor(ctx.conn, task_id)[0]
        out = merge(ctx, task_id, gh, url, g.head, f"auto (setting github.merge, actor {actor})", auto=True)
        if "merged" in out:
            return out
        blocks = [out["merge_refused"]]
    withdraw(ctx.conn, task_id, "pr_merge")
    preview = f"merge {url} at {g.head[:12] or '?'} (squash, no admin bypass)"
    aid = ask(ctx.conn, task_id, "pr_merge", {"url": url, "head": g.head}, preview,
              "not merged by itself: " + "; ".join(blocks), asker="harness")
    ctx.log.append(task_id, "pr.merge_asked", {"url": url, "head": g.head, "blocks": blocks})
    return {"approval_id": aid, "blocks": blocks, "notification": sched.notify_parked(ctx, task_id, aid)}
