from __future__ import annotations

import os
import re
import shutil
import time
from contextlib import closing, suppress
from pathlib import Path

from .db import chain_lock, connect
from .events import GENESIS, EventLog, sha256_hex
from .integrity import ANCHOR_REWRITTEN, REVOKED, TOMBSTONE, _classify

LIVE = ("running", "paused")
TASK_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
DELETE = ("arsenal", "artifacts", "approvals", "plans", "sessions", "channel_routes", "conversation_tasks",
          "review_decisions", "monitor_flags", "deviations", "notifications")
DETACH = ("schedule_firings", "webhook_deliveries")
FOLDERS = ("shadow", "runs")  # one folder per task in each: its file checkpoints, and its board


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def with_descendants(conn, ids: list[str]) -> list[str]:
    out = list(dict.fromkeys(ids))
    frontier = out
    while frontier:
        marks = ",".join("?" * len(frontier))
        kids = [r[0] for r in conn.execute(f"SELECT id FROM tasks WHERE parent_id IN ({marks})", frontier)]
        frontier = [k for k in kids if k not in out]
        out += frontier
    return out


def _erase(config, ids) -> list[str]:
    left = []
    for name in FOLDERS:
        parent = Path(config.resolve_state(name)).resolve()
        for t in ids:
            d = (parent / t).resolve()
            if d.parent != parent or not d.is_dir():
                continue
            shutil.rmtree(d, ignore_errors=True)
            if d.exists():  # Windows does not delete a read-only file, and git writes its objects read-only
                for folder, inner, files in os.walk(d):
                    inner[:] = [x for x in inner if Path(folder, x).resolve() == Path(folder, x)]  # not through a link
                    for f in files:
                        p = Path(folder, f)
                        with suppress(OSError):
                            if not p.is_symlink():
                                p.chmod(0o600)
                shutil.rmtree(d, ignore_errors=True)
            if d.exists() and t not in left:
                left.append(t)
    return left


def finish_removals(config, conn) -> None:
    here = {p.name for name in FOLDERS if (parent := Path(config.resolve_state(name))).is_dir() for p in parent.iterdir()}
    if here:
        gone = {r[0] for r in conn.execute("SELECT task_id FROM task_tombstones WHERE task_id NOT IN (SELECT id FROM tasks)")}
        _erase(config, [t for t in here & gone if TASK_ID.fullmatch(t)])


def remove_tasks(ctx, ids: list[str], conversation: str | None = None) -> dict:
    conn, log = ctx.conn, ctx.log
    ids = with_descendants(conn, ids)
    marks = ",".join("?" * len(ids))
    rows = dict(conn.execute(f"SELECT id, status FROM tasks WHERE id IN ({marks})", ids).fetchall())
    if len(rows) != len(ids) or not all(TASK_ID.fullmatch(i) for i in ids):
        raise Refused(404, "no such task")
    live = [i for i in ids if rows[i] in LIVE]
    if live:
        raise Refused(409, f"{len(live)} task(s) are running or paused; stop them first")
    with chain_lock(conn):
        heads = ctx.anchor.chain_heads()
        for t in ids:
            ok, bad = log.verify(t)
            if not ok or _classify(conn, log, t, heads.get(t)) == ANCHOR_REWRITTEN:
                raise Refused(409, f"{t}'s record already fails verification; deleting it would destroy the evidence")
        keys = [e["payload"].get("key") for t in ids for e in log.events(t, "tool.intent")]
        counts = {t: log.count(t) for t in ids}
        now, last = time.time(), {t: log.head(t) or GENESIS for t in ids}
        marked, committed = [], False
        with closing(connect(conn.execute("PRAGMA database_list").fetchone()[2])) as w:
            w.execute("PRAGMA secure_delete = ON")
            try:
                for t in ids:
                    ctx.anchor.record(TOMBSTONE + t, last[t])
                    marked.append(t)
                w.execute("BEGIN IMMEDIATE")
                try:
                    made_from = {sha256_hex(c) for (c,) in w.execute(
                        f"SELECT content FROM artifacts WHERE kind = 'tool_output' AND task_id IN ({marks})", ids)}
                    summaries = [k for k, source in w.execute("SELECT key, source_hash FROM semantic_cache").fetchall()
                                 if source in made_from]
                    w.executemany("DELETE FROM semantic_cache WHERE key = ?", [(k,) for k in summaries])
                    EventLog(w).delete_removed_tasks(ids)
                    w.execute(f"DELETE FROM search_index WHERE task_id IN ({marks})", ids)
                    for table in DELETE:
                        w.execute(f"DELETE FROM {table} WHERE task_id IN ({marks})", ids)
                    for table in DETACH:
                        w.execute(f"UPDATE {table} SET task_id = NULL WHERE task_id IN ({marks})", ids)
                    for k in filter(None, keys):
                        w.execute("DELETE FROM receipts WHERE idempotency_key = ?", (k,))
                    for t in ids:
                        w.execute("INSERT OR REPLACE INTO task_tombstones(task_id, removed_at, head, events) "
                                  "VALUES (?,?,?,?)", (t, now, last[t], counts.get(t, 0)))
                    w.execute(f"DELETE FROM tasks WHERE id IN ({marks})", ids)
                    w.execute("DELETE FROM conversations WHERE id = ?", (conversation,))
                    w.execute("INSERT INTO search_index(search_index) VALUES ('optimize')")
                    w.execute("COMMIT")
                except BaseException:
                    w.execute("ROLLBACK")
                    raise
                committed = True
                w.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except BaseException:
                if not committed:
                    for t in marked:
                        ctx.anchor.record(TOMBSTONE + t, REVOKED)
                raise
    out = {"removed": ids, "records": sum(counts.values())}
    if left := _erase(ctx.config, ids):
        out["unfinished"] = left
    return out
