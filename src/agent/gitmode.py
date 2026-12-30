from __future__ import annotations

import functools
import hashlib
import os
import subprocess
from pathlib import Path
from .keystore import scrubbed
from .scratch import scratch

WORKTREES = ".bucephalus-worktrees"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
IDENTITY = {"GIT_AUTHOR_NAME": "bucephalus", "GIT_AUTHOR_EMAIL": "bucephalus@localhost",
            "GIT_COMMITTER_NAME": "bucephalus", "GIT_COMMITTER_EMAIL": "bucephalus@localhost",
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1", "GIT_ATTR_SOURCE": EMPTY_TREE}
HARDEN = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", f"core.attributesFile={os.devnull}",
          "-c", "core.autocrlf=false", "-c", "core.protectNTFS=true", "-c", "core.protectHFS=true")


class GitModeError(RuntimeError):
    pass


@functools.lru_cache(maxsize=1)
def attr_source_honoured() -> bool:
    env = {**os.environ, **IDENTITY}
    try:
        with scratch("bucephalus-attrprobe-") as d:
            subprocess.run(["git", "init", "-q", d], capture_output=True, timeout=30, env=env, check=True)  # noqa: S603, S607
            Path(d, ".gitattributes").write_text("probe filter=probe" + chr(10), encoding="utf-8")
            out = subprocess.run(["git", "-C", d, "check-attr", "filter", "--", "probe"], capture_output=True,  # noqa: S603, S607
                                 text=True, timeout=30, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().endswith("filter: unspecified")


def git(where, *args, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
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
        r = git(root, "rev-parse", "--show-toplevel", check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip()
    return Path(out).resolve() if r.returncode == 0 and out else None


def git_dirs(where) -> tuple[Path, Path]:
    out = git(where, "rev-parse", "--absolute-git-dir", "--git-common-dir").stdout.splitlines()
    if len(out) != 2:
        raise GitModeError(f"git did not name one git directory and one common directory for {where}")
    gitdir, common = Path(out[0].strip()).resolve(), Path(out[1].strip())
    return gitdir, (common if common.is_absolute() else Path(where) / common).resolve()


def _dotgit(top: Path) -> str:
    p = top / ".git"
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"


def identity(top: Path, dirs: tuple[Path, Path] | None = None) -> dict:
    gitdir, common = dirs or git_dirs(top)
    return {"gitdir": str(gitdir), "common": str(common), "dotgit": _dotgit(top)}


def commit_scope(root, scopes: list[str], branch: str, message: str, expect: dict | None = None,
                 empty: bool = True) -> str | None:
    top = toplevel(root)
    if top is None or not scopes:
        return None
    gitdir, common = git_dirs(top)
    if expect is not None and identity(top, (gitdir, common)) != expect:
        raise GitModeError("the worktree no longer points at the repository it was made from")
    for s in scopes:
        p = (Path(root).resolve() / s).resolve()
        for guarded in (gitdir, common, top / ".git"):
            if guarded == p or p in guarded.parents:
                raise GitModeError(f"the artifact scope {s!r} covers the repository's .git; git mode refuses it")
    head = git(top, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip()
    tree = scope_tree(top, root, scopes, head)
    if not empty and head and git(top, "rev-parse", f"{head}^{{tree}}").stdout.strip() == tree:
        return None
    sha = git(top, "commit-tree", tree, "-m", message, *(["-p", head] if head else [])).stdout.strip()
    git(top, "update-ref", f"refs/heads/{branch}", sha)
    return sha


def scope_tree(top: Path, root, scopes: list[str], base: str) -> str:
    with scratch("bucephalus-gitmode-") as d:
        env = {"GIT_INDEX_FILE": str(Path(d) / "index")}
        if base:
            git(top, "read-tree", base, env=env)
        rels = [os.path.relpath(Path(root).resolve() / s, top) for s in scopes]
        git(top, "add", "-A", "--", *rels, env=env)
        return git(top, "write-tree", env=env).stdout.strip()


def add_worktree(root, name: str, branch: str, start: str = "HEAD") -> tuple[Path, str, dict]:
    top = toplevel(root)
    if top is None:
        raise GitModeError(f"{root} is not inside a git repository")
    path = Path(root).resolve() / WORKTREES / name
    git(top, "worktree", "add", "-q", "-b", branch, str(path), start)
    _, common = git_dirs(top)
    exclude = common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    line = f"/{os.path.relpath(Path(root).resolve() / WORKTREES, top).replace(os.sep, '/')}/"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if line not in text.splitlines():
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + line + "\n", encoding="utf-8")
    return path, os.path.relpath(Path(root).resolve(), top), identity(path)


def open_branch(root, branch: str) -> str | None:
    top = toplevel(root)
    if top is None or not git(top, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip():
        return None
    r = git(top, "update-ref", f"refs/heads/{branch}", "HEAD", "", check=False)
    if r.returncode and git(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode:
        raise GitModeError(f"the branch {branch} could not be made: {(r.stderr or r.stdout).strip()[:300]}")
    return branch


class MergeConflict(GitModeError):
    pass


def merge_into(root, branch: str, source: str, message: str) -> str:
    top = toplevel(root)
    if top is None:
        raise GitModeError(f"{root} is not inside a git repository")
    for _ in range(5):
        tip = git(top, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
        r = git(top, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", tip, source, check=False)
        if r.returncode == 1:
            files = [f for f in r.stdout.split("\0")[1:] if f]
            raise MergeConflict("conflict with the run branch in " + (", ".join(files[:10]) or "unknown files"))
        if r.returncode != 0:
            raise GitModeError(f"git merge-tree failed: {(r.stderr or r.stdout).strip()[:300]}")
        sha = git(top, "commit-tree", r.stdout.split("\0")[0].strip(), "-p", tip, "-p", source, "-m", message).stdout.strip()
        if git(top, "update-ref", f"refs/heads/{branch}", sha, tip, check=False).returncode == 0:
            return sha
    raise GitModeError(f"{branch} kept moving during the merge")


def task_branch_where(ctx, task) -> tuple[dict | None, str, list[str]]:
    row = ctx.log.first(task.id, "git.worktree")
    wt = row["payload"] if row else None
    return (wt, wt["path"], wt["scopes"]) if wt else (None, ctx.config.root, task.contract.artifact_scope)
