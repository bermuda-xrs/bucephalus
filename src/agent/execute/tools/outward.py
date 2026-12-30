from __future__ import annotations

import subprocess
from pathlib import Path

from ...kernel.types import Taint
from ...shown import cut
from .spec import _STR, ToolSpec, _s


def tool_append_to_outbox(ctx, task, to: str, body: str) -> dict:
    from ...kernel.integrity import _only_writer

    outbox = ctx.config.resolve_state("runs") / "outbox.log"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    line = f"{task.id}\t{to}\t{body!r}\n"
    with _only_writer(outbox.with_name(outbox.name + ".lock")), outbox.open("a", encoding="utf-8") as f:
        f.write(line)
    return {"ok": True, "to": to, "written_to": str(outbox), "sent": False}


APPEND_TO_OUTBOX = ToolSpec(
    "append_to_outbox",
    tool_append_to_outbox,
    _s(to=_STR, body=_STR),
    side_effecting=True,
    max_arg_taint=Taint.USER,
    output_taint=Taint.TRUSTED,
    description="write a message to the local outbox file (nothing is sent)",
)


def tool_git_push(ctx, task, remote: str = "origin", branch: str | None = None) -> dict:
    root = Path(ctx.config.root)
    if not (root / ".git").exists():
        return {"ok": False, "error": f"{root} is not a git repository"}

    def _git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            ["git", *args], cwd=str(root), capture_output=True, text=True, timeout=120
        )

    if branch is None:
        head = _git("rev-parse", "--abbrev-ref", "HEAD")
        if head.returncode != 0:
            return {"ok": False, "error": head.stderr.strip()[:400]}
        branch = head.stdout.strip()

    remotes = _git("remote")
    if remote not in remotes.stdout.split():
        return {
            "ok": False,
            "error": f"no remote named {remote!r}; configured: "
                     f"{remotes.stdout.split() or 'none'}",
        }

    proc = _git("push", remote, branch)
    return {
        "ok": proc.returncode == 0,
        "remote": remote,
        "branch": branch,
        "stdout": cut(proc.stdout.strip(), 2000),
        "stderr": cut(proc.stderr.strip(), 2000),
    }


GIT_PUSH = ToolSpec(
    "git_push",
    tool_git_push,
    {"type": "object", "properties": {"remote": _STR, "branch": _STR},
     "required": []},
    side_effecting=True,
    max_arg_taint=Taint.TRUSTED,
    output_taint=Taint.TRUSTED,
    required_capability="trusted",
    description="push commits to a remote (always parks for a human)",
)


def tool_pr_push(ctx, task, branch: str | None = None, remote: str = "origin", force: bool = False) -> dict:
    from ...github.client import Gh
    from ...github.pr import pr_push
    from ...gitmode import GitModeError

    try:
        out = pr_push(ctx, task, Gh(cwd=ctx.config.root), remote=remote, branch=branch, force=force)
    except (GitModeError, OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "error": str(e)[:400]}
    return {"ok": True, "url": out["url"], "branch": out["branch"]}


PR_PUSH = ToolSpec(
    "pr_push",
    tool_pr_push,
    {"type": "object", "properties": {"branch": _STR, "remote": _STR, "force": {"type": "boolean"}},
     "required": []},
    side_effecting=True,
    max_arg_taint=Taint.TRUSTED,
    output_taint=Taint.TRUSTED,
    description="push this GitHub task's own bucephalus/<task-id> branch to origin and open or update "
                "its draft PR; never forces, never any other ref",
)


SPECS = (APPEND_TO_OUTBOX, GIT_PUSH, PR_PUSH,)
