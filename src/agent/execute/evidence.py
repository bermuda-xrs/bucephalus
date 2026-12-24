from __future__ import annotations

import json
import os
from pathlib import Path

from ..shown import cut

WRITERS = ("write_file", "edit_file", "apply_patch", "edit_lines")


def schema_route(ctx, backend) -> bool:
    return (backend.cfg.needs_action_envelope and backend.cfg.tool_call_mode != "native"
            and backend.cfg.action_protocol != "tags" and ctx.config.mechanisms.constrained_calls
            and backend.cfg.model_server == "ollama")


def written_files(ctx, task) -> tuple[list[str], str]:
    from ..security.capabilities import is_protected, task_state_paths, within_scope

    files, diag = [], ""
    for content, origin in ctx.conn.execute("SELECT content, origin_json FROM artifacts WHERE task_id=? AND "
                                            "kind='tool_output' ORDER BY created_at, rowid", (task.id,)):
        o = json.loads(origin)
        if o.get("tool") in WRITERS:
            try:
                head = json.loads(content.split(chr(10) + "---" + chr(10), 1)[0])
            except ValueError:
                head = {}
            path = head.get("path") if isinstance(head, dict) and head.get("ok") else None
            if path and path not in files:
                files.append(path)
        if o.get("tool") in (*WRITERS, "run_command"):
            diag = cut(content, 1000)
    shown, state, root = [], task_state_paths(ctx, task), str(ctx.config.root)
    if len(files) > 3:
        shown.append(f"--- {len(files) - 3} more written files are not shown")
    for path in files[-3:]:
        whole = os.path.abspath(path)
        if (str(Path(whole).resolve()) != whole or not within_scope({"path": whole}, task.contract.artifact_scope, root)[0]
                or is_protected(whole, root, state)):
            shown.append(f"--- {path} (not shown: outside the scope, protected, or reached through a link)")
            continue
        try:
            shown.append(f"--- {path}" + chr(10) + cut(Path(whole).read_text(encoding="utf-8", errors="replace"), 1500))
        except OSError:
            shown.append(f"--- {path} (could not be read)")
    return shown, diag
