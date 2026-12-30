from __future__ import annotations

import base64
import json
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..channel.telegram import send_to_allowed
from ..execute.isolate import IsolatedResult, IsolationUnavailable, run_isolated
from ..kernel.types import Taint, TaskStatus, VerifyResult
from ..retries import notice
from ..runlock import RunLockBusy, task_lock
from ..security.origin import GITHUB, channel_budget
from .checks import FAILED, check_runs
from .notify import insert, plain

LOG_MAX = 20000
SHA = re.compile(r"^[0-9a-f]{40}$")
NOT_RUN = ("not run: no isolation (G-X) is wired, so the PR's tests were not run here; "
           "GitHub's CI runs them after the push")
API_REPOS = "https://api.github.com/repos/"
UNNAMED = "GitHub did not say which repository the pull request's head is in"

RunIsolated = Callable[..., IsolatedResult]


def isolator(ctx) -> RunIsolated | None:
    return run_isolated


def rounds(log, task_id: str) -> int:
    return log.count(task_id, "github.repair")


def round_open(log, task_id: str) -> bool:
    row = log.last(task_id, "github.repair", "github.repaired")
    return row is not None and row["type"] == "github.repair"


def notify_owner(ctx, task_id: str, repo: str, kind: str, branch: str, url: str, result: str) -> None:
    detail = {"repo": repo, "event": kind, "branch": branch, "result": result, "url": plain(url, 300)}
    insert(ctx, "n_" + uuid.uuid4().hex[:12], "github.repair", detail, time.time(), task_id)
    send_to_allowed(ctx, f"{repo} {branch}: {result}\n(link in bucephalus notifications)")


def awaiting_retry(log, task_id: str) -> dict | None:
    last = log.last(task_id, "github.retry", "retry.stopped", "task.status_changed")
    return last if last and last["type"] == "github.retry" else None


def _joinable(ctx, task) -> bool:
    return round_open(ctx.log, task.id) and (task.status == TaskStatus.PENDING or awaiting_retry(ctx.log, task.id) is not None)


def _waits(ctx, task) -> str | None:
    from ..kernel.tasks import load_task, superseded

    name = f"bucephalus/{task.id}"
    if task.status == TaskStatus.RUNNING:
        try:
            with task_lock(ctx, task.id):
                if load_task(ctx.conn, task.id).status == TaskStatus.RUNNING:
                    return f"The program that ran the task of {name} ended; the task is started again"
            return f"The task of {name} has just stopped"
        except RunLockBusy:
            return f"The task of {name} is still running"
    if task.status == TaskStatus.PAUSED and not superseded(ctx.conn, task.id):
        return f"The task of {name} waits for an answer"
    if task.status == TaskStatus.DONE and _push_asked(ctx, task.id):
        return f"The push of {name} waits for an answer"
    if task.status == TaskStatus.DONE and not round_open(ctx.log, task.id):  # a comment during the checks opens the next round
        from .runner import _unfinished_push

        if _unfinished_push(ctx, task.id):
            return f"The push of {name} has not been made yet"
    return None


def still_waits(ctx, payload: dict) -> bool:
    from ..kernel.tasks import load_task
    from . import intake

    m = intake.TASK_BRANCH.fullmatch(str(intake._facts(payload)["branch"]))
    if not m or ctx.conn.execute("SELECT 1 FROM tasks WHERE id=? AND origin=?", (m.group(1), GITHUB)).fetchone() is None:
        return False
    return _waits(ctx, load_task(ctx.conn, m.group(1))) is not None


def _capped_before(ctx, task_id: str) -> bool:
    return ctx.conn.execute("SELECT 1 FROM notifications WHERE task_id=? AND kind='github.repair' "
                            "AND json_extract(detail_json,'$.result') LIKE 'stopped%'", (task_id,)).fetchone() is not None


def _head_repo(pr: dict) -> str | None:
    # a polled event can leave the full name out and give only the address
    r = (pr.get("head") or {}).get("repo") or {}
    return str(r.get("full_name") or r.get("url") or "").lower().removeprefix(API_REPOS) or None


def _not_ours(ctx, task_id: str, repo: str, kind: str, payload: dict) -> str | None:
    row = ctx.log.last(task_id, "pr.opened", "pr.pushed")
    if row is None:
        return "the task has no pull request"
    pr = row["payload"]
    if kind == "review_comment":
        p = payload.get("pull_request") or {}
        number, head_repo = p.get("number"), _head_repo(p)
        if head_repo is None:
            return UNNAMED
        if head_repo != repo:
            return f"the pull request's head is not in {repo}"
        if not isinstance(number, int) or isinstance(number, bool) or \
                str(pr.get("url") or "").rsplit("/", 1)[-1] != str(number):
            return "the pull request is not the one Bucephalus opened for this task"
        return None
    run = payload.get("check_suite") or payload.get("workflow_run") or {}
    if "workflow_run" in payload and str((payload.get("workflow_run", {}).get("head_repository") or {}).get(
            "full_name") or "").lower() != repo:
        return f"the run's head is not in {repo}"
    if not pr.get("head") or run.get("head_sha") != pr.get("head"):
        return "the failed check is not on the commit Bucephalus pushed"
    return None


def _push_asked(ctx, task_id: str) -> bool:
    return ctx.conn.execute("SELECT 1 FROM approvals WHERE task_id=? AND tool='pr_push' AND consumed_at IS NULL "
                            "AND status IN ('pending', 'approved')", (task_id,)).fetchone() is not None


def _failing_checks(ctx, client, repo: str, payload: dict) -> list[dict]:
    run = payload.get("check_suite") or payload.get("workflow_run") or {}
    sha = str(run.get("head_sha") or "")
    if not SHA.fullmatch(sha):
        return []
    runs, _ = check_runs(ctx.config.github.policy.client(client, repo), f"repos/{repo}/commits/{sha}/check-runs")
    out, left = [], LOG_MAX
    for c in runs:
        if c.get("conclusion") in FAILED and left > 0:
            o = c.get("output") if isinstance(c.get("output"), dict) else {}
            text = "\n".join(str(o.get(k) or "") for k in ("title", "summary", "text")).strip()[:left]
            left -= len(text)
            out.append({"name": str(c.get("name") or "?")[:200], "output": text})
    return out


def reenter(ctx, client, event: str, delivery: str, payload: dict, repo: str, actor: str, kind: str, key: str) -> dict:
    from ..kernel.tasks import load_task
    from . import intake

    f = intake._facts(payload)
    m = intake.TASK_BRANCH.fullmatch(str(f["branch"]))
    row = m and ctx.conn.execute("SELECT id FROM tasks WHERE id=? AND origin=?", (m.group(1), GITHUB)).fetchone()
    if not row:
        return intake._drop(ctx, actor, f"a {kind} on a branch that is no GitHub task's", payload)
    task, branch = load_task(ctx.conn, row[0]), m.group(0)
    if why := _not_ours(ctx, task.id, repo, kind, payload):
        if why == UNNAMED:
            notice(ctx, task.id, "github.trouble", {"text": (
                f"A review comment of {actor} on {branch} in {repo} was not acted on: {UNNAMED}. Read it on GitHub")})
        return intake._drop(ctx, actor, why, payload)
    n, cap = rounds(ctx.log, task.id), ctx.config.github.repair_rounds
    joining = _joinable(ctx, task)
    if not joining and (why := _waits(ctx, task)):
        raise intake.Later(why)
    if not joining and task.status != TaskStatus.DONE:
        refused = "not repaired: a correction took the place of the task" if task.status == TaskStatus.PAUSED else \
            f"not repaired: the task is {task.status.value}"
        notify_owner(ctx, task.id, repo, kind, branch, f["url"], refused)
        return intake._drop(ctx, actor, refused, payload)
    if not joining and n >= cap:
        if not _capped_before(ctx, task.id):
            notify_owner(ctx, task.id, repo, kind, branch, f["url"], f"stopped after {cap} repair rounds")
        return intake._drop(ctx, actor, f"the task behind {branch} has had {cap} repair rounds", payload)
    body = {**payload, "failing_checks": _failing_checks(ctx, client, repo, payload)} if kind == "check_failed" \
        else payload
    raw = json.dumps(body, indent=1, sort_keys=True)
    if not joining:
        intake.room(ctx)
        return _take(ctx, task, event, delivery, raw, repo, actor, kind, key, f, branch, n + 1, joining)
    try:
        with task_lock(ctx, task.id):  # a run that starts now has read its goal already
            task = load_task(ctx.conn, task.id)
            if _joinable(ctx, task):
                return _take(ctx, task, event, delivery, raw, repo, actor, kind, key, f, branch, n, joining)
    except RunLockBusy:
        pass
    raise intake.Later(f"The repair round of {branch} is just starting")


def _take(ctx, task, event: str, delivery: str, raw: str, repo: str, actor: str, kind: str, key: str, f: dict, branch: str,
          n: int, joining: bool) -> dict:
    from ..control import files
    from ..kernel.asks import withdraw
    from ..kernel.tasks import reopen
    from ..ledger.artifacts import write_artifact
    from . import intake

    rel = intake.inbox_path(ctx, task.contract.artifact_scope[0], delivery)
    files.drop(ctx, task, rel, base64.b64encode(raw.encode()).decode())
    aid = write_artifact(ctx.conn, task.id, "github.event", raw, Taint.UNTRUSTED, {"source": "github"})
    ctx.log.append(task.id, "artifact.written", {"id": aid, "kind": "github.event", "taint": Taint.UNTRUSTED.value})
    ctx.taint_tracker(task.id).observe(raw, Taint.UNTRUSTED)
    number = f["number"] if isinstance(f["number"], int) and not isinstance(f["number"], bool) else "?"
    ctx.log.append(task.id, "github.event", {"actor": actor, "kind": kind, "repo": repo, "event": event,
                                             "number": number, "branch": branch, "delivery": delivery})
    note = f"[repair round {n}] " + intake.GOALS[kind].format(repo=repo, number=number, branch=branch) \
        + intake.SUFFIX.format(path=rel)
    if joining:
        reopen(ctx.conn, ctx.log, task, note, task.budget)
        intake.link(ctx, key, task.id)
        return {"action": "joined", "task_id": task.id, "round": n}
    withdraw(ctx.conn, task.id, "pr_merge", ("pending", "approved"))
    ctx.log.append(task.id, "github.repair", {"round": n, "kind": kind, "delivery": delivery, "actor": actor,
                                              "branch": branch})
    reopen(ctx.conn, ctx.log, task, note, channel_budget(ctx.config.limits))
    intake.link(ctx, key, task.id)
    return {"action": "reopened", "task_id": task.id, "round": n}


def _checks(ctx, task, where: Path, run_isolated: RunIsolated | None) -> tuple[VerifyResult, str]:
    from ..ledger.artifacts import write_artifact

    cfg, why = ctx.config.github, NOT_RUN
    if run_isolated is not None:
        try:
            r = run_isolated(where, list(cfg.repair_checks), timeout_s=cfg.repair_timeout_s)
        except IsolationUnavailable as e:
            why = f"not run: isolation is unavailable ({plain(str(e))})"
        else:
            out = str(r.output)[-LOG_MAX:]
            aid = write_artifact(ctx.conn, task.id, "github.checks_log", out, Taint.UNTRUSTED, {"source": "isolated"})
            ctx.log.append(task.id, "artifact.written", {"id": aid, "kind": "github.checks_log",
                                                         "taint": Taint.UNTRUSTED.value})
            ctx.taint_tracker(task.id).observe(out, Taint.UNTRUSTED)
            ok = r.exit_code == 0 and not r.timed_out
            label = "passed" if ok else "timed out" if r.timed_out else f"failed (exit {r.exit_code})"
            return VerifyResult(passed=ok, score=1.0 if ok else 0.0, verifier_id="pr_checks",
                                observation=f"{' '.join(cfg.repair_checks)}: {label}\n{out[-1500:]}"), label
    return VerifyResult(passed=True, score=0.0, observation=why, verifier_id="pr_checks_not_run"), why


def finish_round(ctx, task, result, run_isolated: RunIsolated | None) -> dict:
    from ..assure.judge import JudgeVerifier
    from ..execute.loop.outcome import git_commit, is_done
    from ..gitmode import task_branch_where
    from .pr import task_repo

    n = rounds(ctx.log, task.id)
    _, where, scopes = task_branch_where(ctx, task)
    record = {"round": n, "checks": "not reached", "judge": "not reached", "sha": None}
    sha = None
    if not is_done(result.status):
        outcome = f"the fix ended {result.status}"
    else:
        check, record["checks"] = _checks(ctx, task, Path(where), run_isolated)
        if rounds(ctx.log, task.id) != n:  # the poller goes on during the checks, and a new comment reopened the task
            return {"round": n, "repair": "a newer round took over"}
        j = JudgeVerifier(ctx).check(str(result.answer or ""), task.contract.model_copy(
            update={"artifact_scope": scopes}), root=where, task=task, mechanical=[check])
        ctx.log.append(task.id, "verify.passed" if j.passed else "verify.failed",
                       {"verifier": j.verifier_id, "score": round(j.score, 4), "detail": j.observation})
        record["judge"] = "pass" if j.passed else "fail"
        sha = git_commit(ctx, task, empty=False) if j.passed else None
        outcome = "committed" if sha else "checks failed" if not check.passed else \
            "judge failed" if not j.passed else "nothing to commit"
        if j.passed and not sha and ctx.log.has(task.id, "git.skipped", since=ctx.log.last(task.id, "github.repair")["seq"]):
            outcome = "the commit failed; the reason is in the task's record"  # git's own words can hold paths, and the PR shows this
    ctx.log.append(task.id, "github.repaired", {**record, "sha": sha, "result": outcome})
    if sha:
        return {"round": n, "committed": sha}
    row = ctx.log.last(task.id, "github.repair")
    notify_owner(ctx, task.id, task_repo(ctx.conn, task.id), row["payload"]["kind"], f"bucephalus/{task.id}", "",
                 f"repair round {n} not pushed: {outcome}")
    return {"round": n, "repair": outcome}
