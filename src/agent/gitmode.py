from __future__ import annotations

import functools
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from .keystore import scrubbed

WORKTREES = ".bucephalus-worktrees"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
IDENTITY = {"GIT_AUTHOR_NAME": "bucephalus", "GIT_AUTHOR_EMAIL": "bucephalus@localhost",
            "GIT_COMMITTER_NAME": "bucephalus", "GIT_COMMITTER_EMAIL": "bucephalus@localhost",
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1", "GIT_ATTR_SOURCE": EMPTY_TREE}
HARDEN = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", f"core.attributesFile={os.devnull}",
          "-c", "core.autocrlf=false", "-c", "core.protectNTFS=true", "-c", "core.protectHFS=true")


GH = ("gh",)
NET = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", "-c", "core.sshCommand=ssh",
       "-c", "protocol.ext.allow=never")


class GitModeError(RuntimeError):
    pass


@functools.lru_cache(maxsize=1)
def attr_source_honoured() -> bool:
    env = {**os.environ, **IDENTITY}
    try:
        with tempfile.TemporaryDirectory(prefix="bucephalus-attrprobe-") as d:
            subprocess.run(["git", "init", "-q", d], capture_output=True, timeout=30, env=env, check=True)  # noqa: S603, S607
            Path(d, ".gitattributes").write_text("probe filter=probe" + chr(10), encoding="utf-8")
            out = subprocess.run(["git", "-C", d, "check-attr", "filter", "--", "probe"], capture_output=True,  # noqa: S603, S607
                                 text=True, timeout=30, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().endswith("filter: unspecified")


def _git(where, *args, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    if not attr_source_honoured():
        raise GitModeError("this git does not honour an empty attribute source (GIT_ATTR_SOURCE), so a filter in the "
                           "repository's config could run; git mode refuses")
    r = subprocess.run(["git", "-C", str(where), *HARDEN, *args], capture_output=True, text=True,  # noqa: S603, S607
                       encoding="utf-8", errors="replace", timeout=120, env={**scrubbed(dict(os.environ)), **IDENTITY, **(env or {})})
    if check and r.returncode != 0:
        raise GitModeError(f"git {next(a for a in args[::2] if a != '-c')} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def toplevel(root) -> Path | None:
    try:
        r = _git(root, "rev-parse", "--show-toplevel", check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip()
    return Path(out).resolve() if r.returncode == 0 and out else None


def git_dirs(where) -> tuple[Path, Path]:
    gitdir = Path(_git(where, "rev-parse", "--absolute-git-dir").stdout.strip()).resolve()
    common = Path(_git(where, "rev-parse", "--git-common-dir").stdout.strip())
    return gitdir, (common if common.is_absolute() else Path(where) / common).resolve()


def _dotgit(top: Path) -> str:
    p = top / ".git"
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"


def identity(top: Path) -> dict:
    gitdir, common = git_dirs(top)
    return {"gitdir": str(gitdir), "common": str(common), "dotgit": _dotgit(top)}


def commit_scope(root, scopes: list[str], branch: str, message: str, expect: dict | None = None) -> str | None:
    top = toplevel(root)
    if top is None or not scopes:
        return None
    if expect is not None and identity(top) != expect:
        raise GitModeError("the worktree no longer points at the repository it was made from")
    gitdir, common = git_dirs(top)
    for s in scopes:
        p = (Path(root).resolve() / s).resolve()
        for guarded in (gitdir, common, top / ".git"):
            if guarded == p or p in guarded.parents:
                raise GitModeError(f"the artifact scope {s!r} covers the repository's .git; git mode refuses it")
    head = _git(top, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip()
    tree = _scope_tree(top, root, scopes, head)
    sha = _git(top, "commit-tree", tree, "-m", message, *(["-p", head] if head else [])).stdout.strip()
    _git(top, "update-ref", f"refs/heads/{branch}", sha)
    return sha


def _scope_tree(top: Path, root, scopes: list[str], base: str) -> str:
    with tempfile.TemporaryDirectory(prefix="bucephalus-gitmode-") as d:
        env = {"GIT_INDEX_FILE": str(Path(d) / "index")}
        if base:
            _git(top, "read-tree", base, env=env)
        rels = [os.path.relpath(Path(root).resolve() / s, top) for s in scopes]
        _git(top, "add", "-A", "--", *rels, env=env)
        return _git(top, "write-tree", env=env).stdout.strip()


def add_worktree(root, name: str, branch: str, start: str = "HEAD") -> tuple[Path, str, dict]:
    top = toplevel(root)
    if top is None:
        raise GitModeError(f"{root} is not inside a git repository")
    path = Path(root).resolve() / WORKTREES / name
    _git(top, "worktree", "add", "-q", "-b", branch, str(path), start)
    _, common = git_dirs(top)
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    line = f"/{os.path.relpath(Path(root).resolve() / WORKTREES, top).replace(os.sep, '/')}/"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if line not in text.splitlines():
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + line + "\n", encoding="utf-8")
    return path, os.path.relpath(Path(root).resolve(), top), identity(path)


def task_branch_where(ctx, task) -> tuple[dict | None, str, list[str]]:
    row = ctx.conn.execute("SELECT payload_json FROM events WHERE task_id=? AND type='git.worktree'", (task.id,)).fetchone()
    wt = json.loads(row[0]) if row else None
    return (wt, wt["path"], wt["scopes"]) if wt else (None, ctx.config.root, task.contract.artifact_scope)


def _section(title: str, text: str | None) -> str:
    return f"## {title}\n{text.strip()}\n\n" if text and text.strip() else ""


def pr_body(ctx, task, w: dict) -> str:
    from .who import trailers

    runs = ctx.config.resolve_state("runs") / task.id
    read = {n: (runs / f"{n}.md").read_text(encoding="utf-8", errors="replace") if (runs / f"{n}.md").is_file() else None
            for n in ("progress", "verdict")}
    checks = [f"- {p.get('verifier')}: {t.split('.')[1]}" for t, p in (
        (t, json.loads(p)) for t, p in ctx.conn.execute(
            "SELECT type, payload_json FROM events WHERE task_id=? AND type IN ('verify.passed', 'verify.failed') "
            "ORDER BY seq", (task.id,)))]
    m = ctx.telemetry.metrics(task.id)
    cost = f"${m.cost_usd:.4f} over {m.n_calls} model calls" if m.n_calls else None
    whos = [*trailers(w), f"Push-approved-by: {w['push_approved_by']}", f"GitHub-actor: {w.get('github_actor') or 'none'}"]
    body = (_section("Goal", task.contract.goal) + _section("Progress", read["progress"])
            + _section("Verdict", read["verdict"]) + _section("Checks", "\n".join(checks) or "none recorded")
            + _section("Cost", cost) + _section("Who", "\n".join(f"- {x}" for x in whos))
            + "---\nOpened as a draft by Bucephalus. Bucephalus never merges.\n")
    return body.replace("@", "\uff20")


def pr_offer(conn, task_id: str) -> str | None:
    if conn.execute("SELECT 1 FROM events WHERE task_id=? AND type='git.committed' LIMIT 1", (task_id,)).fetchone():
        return f"open a draft PR: bucephalus pr {task_id}"
    return None


def pr_open(ctx, task, remote: str = "origin", branch: str | None = None) -> dict:
    from .security.origin import is_unattended
    from .who import local_user

    if is_unattended(task.origin):
        raise GitModeError(f"a {task.origin} task cannot open a pull request; only an attended task can")
    top, default, branch, w = _checked_push(ctx, task, remote, branch, local_user(ctx.config))
    return _draft(ctx, task, top, default, branch, w)


def pr_push(ctx, task, remote: str = "origin", branch: str | None = None, force: bool = False,
            approved_by: str | None = None) -> dict:
    from .channel import github as gb
    from .security.origin import GITHUB
    from .who import local_user

    if task.origin != GITHUB:
        raise GitModeError(f"pr_push is only for a task started from github; this one is {task.origin}")
    if force:
        raise GitModeError("pr_push never forces a push")
    if remote != "origin":
        raise GitModeError(f"pr_push pushes only to origin, not {remote!r}")
    by = approved_by or f"auto (setting github.mode, set by {local_user(ctx.config)})"
    top, default, branch, w = _checked_push(ctx, task, remote, branch, by)
    r = subprocess.run([*GH, "pr", "list", "--head", branch, "--state", "open", "--json", "url", "--jq", ".[0].url"],  # noqa: S603
                       cwd=str(top), capture_output=True, text=True, timeout=120)
    url = r.stdout.strip() if r.returncode == 0 else ""
    if url.startswith("https://"):
        ctx.log.append(task.id, "pr.pushed", {"url": url, "branch": branch, "who": w})
        out = {"url": url, "branch": branch, "who": w}
    else:
        out = _draft(ctx, task, top, default, branch, w)
    gb.start_watcher(ctx, task.id, branch, gb.Gh(cwd=str(top)))
    return out


def _checked_push(ctx, task, remote: str, branch: str | None, approved_by: str) -> tuple[Path, str, str, dict]:
    from .who import who

    mine = f"bucephalus/{task.id}"
    branch = branch or mine
    if branch != mine:
        raise GitModeError(f"{branch!r} is not this task's branch ({mine}); refusing to push it")
    wt, where, scopes = task_branch_where(ctx, task)
    top = toplevel(where)
    if top is None:
        raise GitModeError(f"{where} is not inside a git repository")
    if _git(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
        raise GitModeError(f"no commit on {branch}; nothing to push")
    if wt and _git(top, "branch", "--show-current").stdout.strip() != branch:
        raise GitModeError(f"the task's worktree is not on {branch}")
    if scopes and _scope_tree(top, where, scopes, branch) != _git(top, "rev-parse", f"{branch}^{{tree}}").stdout.strip():
        raise GitModeError(f"the worktree is dirty: the task's files have changes not committed to {branch}")
    head = _git(top, *NET, "ls-remote", "--symref", remote, "HEAD").stdout
    default = next((ln.split()[1].removeprefix("refs/heads/") for ln in head.splitlines() if ln.startswith("ref:")), "")
    if not branch.startswith("bucephalus/") or branch == default:
        raise GitModeError(f"{branch} is the default branch or is not a bucephalus/ branch; refusing to push to it")
    prot = subprocess.run([*GH, "api", f"repos/{{owner}}/{{repo}}/branches/{branch}", "--jq", ".protected"],  # noqa: S603
                          cwd=str(top), capture_output=True, text=True, timeout=120)
    if prot.returncode == 0 and prot.stdout.strip() == "true":
        raise GitModeError(f"{branch} is protected on the remote; refusing to push to it")
    touched = _git(top, "log", "--format=", "--name-only", branch, "--not", f"--exclude={branch}",
                   "--branches", "--remotes").stdout.splitlines()
    wf = sorted({p for p in touched if p.replace(os.sep, "/").lower().startswith(".github/workflows/")})
    if wf:
        raise GitModeError(f"the diff touches {', '.join(wf)}; Bucephalus never edits .github/workflows/")
    w = {**who(ctx, task), "push_approved_by": approved_by}
    _git(top, *NET, "push", remote, f"refs/heads/{branch}:refs/heads/{branch}")
    return top, default, branch, w


def _draft(ctx, task, top: Path, default: str, branch: str, w: dict) -> dict:
    title = f"bucephalus: {task.contract.goal[:72]}".replace("@", "\uff20")
    r = subprocess.run([*GH, "pr", "create", "--draft", "--head", branch, "--base", default or "main",  # noqa: S603
                        "--title", title, "--body-file", "-"], cwd=str(top), input=pr_body(ctx, task, w),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    url = next((ln.strip() for ln in reversed(r.stdout.splitlines()) if ln.strip().startswith("http")), None)
    if r.returncode != 0 or url is None:
        raise GitModeError(f"gh pr create failed: {(r.stderr or r.stdout).strip()[:300]}")
    ctx.log.append(task.id, "pr.opened", {"url": url, "branch": branch, "base": default, "who": w})
    return {"url": url, "branch": branch, "who": w}
