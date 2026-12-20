from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .. import gitmode
from ..gitmode import GitModeError
from . import checks
from .client import Gh


@dataclass(frozen=True)
class PrState:
    committed: bool
    url: str | None
    head: str | None = None

    @property
    def offerable(self) -> bool:
        return self.committed and self.url is None


def pr_state(conn, task_id: str) -> PrState:
    committed = conn.execute("SELECT 1 FROM events WHERE task_id=? AND type='git.committed' LIMIT 1",
                             (task_id,)).fetchone() is not None
    row = conn.execute("SELECT json_extract(payload_json, '$.url'), json_extract(payload_json, '$.head') FROM events WHERE task_id=? "
                       "AND type IN ('pr.opened', 'pr.pushed') ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
    return PrState(committed, *(row or (None, None)))


def task_repo(conn, task_id: str) -> str:
    row = conn.execute("SELECT json_extract(payload_json, '$.repo') FROM events WHERE task_id=? AND type='github.event' "
                       "ORDER BY seq LIMIT 1", (task_id,)).fetchone()
    return str(row[0] or "") if row else ""


def _section(title: str, text: str | None) -> str:
    return f"## {title}\n{text.strip()}\n\n" if text and text.strip() else ""


def pr_body(ctx, task, w: dict) -> str:
    from ..who import trailers

    runs = ctx.config.resolve_state("runs") / task.id
    read = {n: (runs / f"{n}.md").read_text(encoding="utf-8", errors="replace") if (runs / f"{n}.md").is_file() else None
            for n in ("progress", "verdict")}
    checks_run = [f"- {p.get('verifier')}: {t.split('.')[1]}" for t, p in (
        (t, json.loads(p)) for t, p in ctx.conn.execute(
            "SELECT type, payload_json FROM events WHERE task_id=? AND type IN ('verify.passed', 'verify.failed') "
            "ORDER BY seq", (task.id,)))]
    m = ctx.telemetry.metrics(task.id)
    cost = f"${m.cost_usd:.4f} over {m.n_calls} model calls" if m.n_calls else None
    whos = [*trailers(w), f"Push-approved-by: {w['push_approved_by']}", f"GitHub-actor: {w.get('github_actor') or 'none'}"]
    body = (_section("Goal", task.contract.goal) + _section("Progress", read["progress"])
            + _section("Verdict", read["verdict"]) + _section("Checks", "\n".join(checks_run) or "none recorded")
            + _section("Cost", cost) + _section("Who", "\n".join(f"- {x}" for x in whos))
            + f"---\nOpened as a draft by Bucephalus. Merge setting: github.merge is {ctx.config.github.policy.merge}.\n")
    return body.replace("@", "\uff20")


def pr_open(ctx, task, gh: Gh, remote: str = "origin", branch: str | None = None) -> dict:
    from ..security.origin import is_unattended
    from ..who import local_user

    if is_unattended(task.origin):
        raise GitModeError(f"a {task.origin} task cannot open a pull request; only an attended task can")
    top, default, branch, w, head = _checked_push(ctx, task, gh, remote, branch, local_user(ctx.config))
    return _draft(ctx, task, gh.at(str(top)), default, branch, w, head)


def pr_push(ctx, task, gh: Gh, remote: str = "origin", branch: str | None = None, force: bool = False,
            approved_by: str | None = None) -> dict:
    from ..security.origin import GITHUB
    from ..who import local_user

    if task.origin != GITHUB:
        raise GitModeError(f"pr_push is only for a task started from github; this one is {task.origin}")
    if force:
        raise GitModeError("pr_push never forces a push")
    if remote != "origin":
        raise GitModeError(f"pr_push pushes only to origin, not {remote!r}")
    policy = ctx.config.github.policy
    gh = policy.client(gh, task_repo(ctx.conn, task.id), task.id)
    by = approved_by or policy.auto_push_by(local_user(ctx.config))
    top, default, branch, w, head = _checked_push(ctx, task, gh, remote, branch, by)
    gh = gh.at(str(top))
    if url := gh.open_pr(branch):
        ctx.log.append(task.id, "pr.pushed", {"url": url, "branch": branch, "head": head, "who": w})
        out = {"url": url, "branch": branch, "who": w}
    else:
        out = _draft(ctx, task, gh, default, branch, w, head)
    checks.start_watcher(ctx, task.id, branch, gh)
    return out


def _checked_push(ctx, task, gh: Gh, remote: str, branch: str | None, approved_by: str) -> tuple[Path, str, str, dict, str]:
    from ..who import who

    git = gitmode.git
    mine = f"bucephalus/{task.id}"
    branch = branch or mine
    if branch != mine:
        raise GitModeError(f"{branch!r} is not this task's branch ({mine}); refusing to push it")
    wt, where, scopes = gitmode.task_branch_where(ctx, task)
    top = gitmode.toplevel(where)
    if top is None:
        raise GitModeError(f"{where} is not inside a git repository")
    if git(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
        raise GitModeError(f"no commit on {branch}; nothing to push")
    if wt and git(top, "branch", "--show-current").stdout.strip() != branch:
        raise GitModeError(f"the task's worktree is not on {branch}")
    if scopes and gitmode.scope_tree(top, where, scopes, branch) != git(top, "rev-parse", f"{branch}^{{tree}}").stdout.strip():
        raise GitModeError(f"the worktree is dirty: the task's files have changes not committed to {branch}")
    net, env = gh.git_net()
    head = git(top, *net, "ls-remote", "--symref", remote, "HEAD", env=env).stdout
    default = next((ln.split()[1].removeprefix("refs/heads/") for ln in head.splitlines() if ln.startswith("ref:")), "")
    if not branch.startswith("bucephalus/") or branch == default:
        raise GitModeError(f"{branch} is the default branch or is not a bucephalus/ branch; refusing to push to it")
    if gh.at(str(top)).protected(branch):
        raise GitModeError(f"{branch} is protected on the remote; refusing to push to it")
    touched = git(top, "log", "--format=", "--name-only", branch, "--not", f"--exclude={branch}",
                  "--branches", "--remotes").stdout.splitlines()
    wf = sorted({p for p in touched if p.replace(os.sep, "/").lower().startswith(".github/workflows/")})
    if wf:
        raise GitModeError(f"the diff touches {', '.join(wf)}; Bucephalus never edits .github/workflows/")
    w = {**who(ctx, task), "push_approved_by": approved_by}
    head = git(top, "rev-parse", f"refs/heads/{branch}").stdout.strip()
    git(top, *net, "push", remote, f"refs/heads/{branch}:refs/heads/{branch}", env=env)
    return top, default, branch, w, head


def _draft(ctx, task, gh: Gh, default: str, branch: str, w: dict, head: str) -> dict:
    title = f"bucephalus: {task.contract.goal[:72]}".replace("@", "\uff20")
    r = gh.create_draft(branch, default or "main", title, pr_body(ctx, task, w))
    url = next((ln.strip() for ln in reversed(r.stdout.splitlines()) if ln.strip().startswith("http")), None)
    if r.returncode != 0 or url is None:
        raise GitModeError(f"gh pr create failed: {(r.stderr or r.stdout).strip()[:300]}")
    ctx.log.append(task.id, "pr.opened", {"url": url, "branch": branch, "base": default, "head": head, "who": w})
    return {"url": url, "branch": branch, "who": w}
