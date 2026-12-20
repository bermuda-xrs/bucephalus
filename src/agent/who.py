from __future__ import annotations

import getpass

from .security.origin import is_unattended


def plain(s: str) -> str:
    return s.replace("@", "")


def local_user(config) -> str:
    if config.display_name:
        return plain(config.display_name)
    try:
        return plain(getpass.getuser())
    except (OSError, KeyError, ImportError):
        return "local user"


def who(ctx, task) -> dict:
    approved = []
    for e in ctx.log.events(task.id, "human.approved", "plan.approved"):
        by = e["payload"].get("by")
        if by and by not in approved:
            approved.append(by)
    call = ctx.conn.execute("SELECT backend, model FROM calls WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                            (task.id,)).fetchone()
    ev = ctx.log.first(task.id, "github.event")
    actor = plain(ev["payload"]["actor"]) if ev and ev["payload"].get("actor") else None
    return {"requested_by": actor or (task.origin if is_unattended(task.origin) else local_user(ctx.config)),
            "approved_by": approved, "agent": "Bucephalus", "backend": call[0] if call else None,
            "model": call[1] if call else None, "github_actor": actor}


def trailers(w: dict) -> list[str]:
    via = ", ".join(x for x in (w["backend"], w["model"]) if x)
    return [f"Requested-by: {plain(w['requested_by'])}",
            *[f"Approved-by: {plain(a)}" for a in w["approved_by"] or ["none"]],
            f"Agent: {w['agent']}" + (f" ({via})" if via else "")]
