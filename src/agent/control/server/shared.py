from __future__ import annotations

import json
import threading

from fastapi import HTTPException

from ...kernel.tasks import load_task

_runs: dict[str, threading.Thread] = {}
_runs_lock = threading.Lock()


def task_or_404(ctx, task_id: str):
    try:
        return load_task(ctx.conn, task_id)
    except KeyError:
        raise HTTPException(404, "no such task") from None


def find_preset(ctx, name: str, missing: int = 404) -> dict:
    row = ctx.conn.execute("SELECT body_json FROM presets WHERE name=?", (name,)).fetchone()
    if row is None:
        raise HTTPException(missing, f"no preset named {name!r}")
    return json.loads(row[0])
