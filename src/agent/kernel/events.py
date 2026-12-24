from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

from .db import chain_lock

GENESIS = "0" * 64


def canonical(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


EVENT_TYPES = frozenset(
    {
        "task.created",
        "task.status_changed",
        "task.budget_spent",
        "model.resolved",
        "model.called",
        "model.returned",
        "tool.intent",
        "tool.receipt",
        "artifact.written",
        "compaction.skipped",
        "skill.loaded",
        "delegation.opened",
        "delegation.paused",
        "delegation.closed",
        "verify.attempted",
        "verify.passed",
        "verify.failed",
        "verify.unannounced_pass",
        "task.crashed",
        "task.model_stalled",
        "memory.written",
        "memory.consolidated",
        "memory.tampered",
        "memory.busy",
        "tool.search_failed",
        "tool.not_exposed",
        "tools.restricted",
        "human.approved",
        "human.uploaded",
        "human.removed",
        "human.edited",
        "human.made_folder",
        "human.denied",
        "human.steered",
        "integrity.halt",
        "plan.drafted",
        "plan.approved",
        "plan.rejected",
        "review.requested",
        "review.decided",
        "deviation.detected",
        "review.skipped",
        "channel.approved_by",
        "channel.refused",
        "approval.asked",
        "approval.consumed",
        "skills.frozen",
        "session.opened",
        "session.closed",
        "memory.flush_refused",
        "schedule.fired",
        "notification.raised",
        "task.park_seed",
        "task.seed_restored",
        "integrity.verified",
        "plan.pin_verified",
        "board.written",
        "board.spec_pinned",
        "board.item_taken",
        "board.item_renewed",
        "board.item_done",
        "board.item_blocked",
        "board.item_returned",
        "board.item_paused",
        "board.item_unpaused",
        "board.item_merged",
        "tokens.calibration",
        "conversation.history",
        "verify.continued",
        "stuck.warned",
        "stuck.detected",
        "checkpoint.shadow",
        "checkpoint.skipped",
        "task.rewound",
        "retry.started",
        "retry.stopped",
        "agents_md.loaded",
        "agents_md.skipped",
        "hook.ran",
        "hook.denied",
        "hook.stop_blocked",
        "mcp.started",
        "mcp.failed",
        "mcp.skipped",
        "read_first.held",
        "edit_first.held",
        "compute_first.held",
        "human.message",
        "human.message_delivered",
        "model.window_short",
        "plan.survey",
        "pages.unread_held",
        "workspace.final",
        "action.body_fetched",
        "carry.updated",
        "model.thought",
        "evaluator.returned",
        "evaluator.accepted",
        "git.committed",
        "git.skipped",
        "git.worktree",
        "pr.opened",
        "pr.pushed",
        "pr.merged",
        "pr.merge_asked",
        "pr.merge_refused",
        "github.event",
        "github.checks",
        "github.plan_drafted",
        "github.retry",
        "github.repair",
        "github.repaired",
        "task.reopened",
        "task.preset",
        "budget.warning",
        "budget.stopped",
        "plan_limit.asked",
        "backend.switched",
    }
)


class EventLog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def append(self, task_id: str, etype: str, payload: dict) -> str:
        if etype not in EVENT_TYPES:
            raise ValueError(f"unknown event type {etype!r}")
        with chain_lock(self.conn):
            while True:
                try:
                    return self._link(task_id, etype, payload)
                except sqlite3.IntegrityError as e:
                    # another program took this number between the read and the insert; it moved on, so each try is new
                    if e.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                        raise

    def _link(self, task_id: str, etype: str, payload: dict) -> str:
        row = self.conn.execute(
            "SELECT seq, hash FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        seq = (row[0] + 1) if row else 0
        prev_hash = row[1] if row else GENESIS

        body = canonical(
            {
                "task_id": task_id,
                "seq": seq,
                "type": etype,
                "payload": payload,
            }
        )
        h = sha256_hex(prev_hash + body)

        self.conn.execute(
            """INSERT INTO events(task_id, seq, type, payload_json,
                                  prev_hash, hash, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (task_id, seq, etype, canonical(payload), prev_hash, h, time.time()),
        )
        if self.conn.isolation_level is not None:
            self.conn.commit()
        return h

    def verify(self, task_id: str) -> tuple[bool, int | None]:
        bad, _ = self.verify_from(task_id, None)
        return bad is None, bad

    def verify_from(self, task_id: str, known: tuple[int, str] | None) -> tuple[int | None, tuple[int, str] | None]:
        # known is the last link already checked; returns the first broken number, or the new last link
        seq0, prev = known or (-1, GENESIS)
        if known and not self.conn.execute("SELECT 1 FROM events WHERE task_id=? AND seq=? AND hash=?",
                                           (task_id, seq0, prev)).fetchone():
            return self.verify_from(task_id, None)
        expected = seq0 + 1
        for seq, etype, payload_json, prev_hash, h in self.conn.execute(
                "SELECT seq, type, payload_json, prev_hash, hash FROM events WHERE task_id=? AND seq>? ORDER BY seq ASC",
                (task_id, seq0)).fetchall():
            body = canonical(
                {
                    "task_id": task_id,
                    "seq": seq,
                    "type": etype,
                    "payload": json.loads(payload_json),
                }
            )
            if seq != expected or prev_hash != prev or sha256_hex(prev_hash + body) != h:
                return seq, None
            prev = h
            expected += 1
        return None, (expected - 1, prev) if expected else None

    def head(self, task_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT hash FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return row[0] if row else None

    def events(self, task_id: str, *types: str, since_seq: int = -1, match: dict | None = None) -> list[dict]:
        return self._read(task_id, types, since_seq, match, "ASC")

    def first(self, task_id: str, *types: str, since: int = -1, match: dict | None = None) -> dict | None:
        return next(iter(self._read(task_id, types, since, match, "ASC", 1)), None)

    def last(self, task_id: str, *types: str, since: int = -1, match: dict | None = None) -> dict | None:
        return next(iter(self._read(task_id, types, since, match, "DESC", 1)), None)

    def has(self, task_id: str, *types: str, since: int = -1, match: dict | None = None) -> bool:
        where, params = _where(task_id, types, since, match)
        return self.conn.execute(f"SELECT 1 FROM events WHERE {where} LIMIT 1", params).fetchone() is not None

    def count(self, task_id: str, *types: str) -> int:
        where, params = _where(task_id, types, -1, None)
        return self.conn.execute(f"SELECT COUNT(*) FROM events WHERE {where}", params).fetchone()[0]

    def select(self, columns: str, rest: str = "", params: tuple | list = ()) -> list[tuple]:
        return self.conn.execute(f"SELECT {columns} FROM events {rest}", params).fetchall()

    def delete_removed_tasks(self, task_ids: list[str]) -> None:
        self.conn.execute(f"DELETE FROM events WHERE task_id IN ({','.join('?' * len(task_ids))})", task_ids)

    def _read(self, task_id, types, since, match, order, limit=-1) -> list[dict]:
        where, params = _where(task_id, types, since, match)
        rows = self.conn.execute(
            f"SELECT seq, type, payload_json, created_at FROM events WHERE {where} ORDER BY seq {order} LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [
            {"seq": seq, "type": etype, "payload": json.loads(payload_json), "created_at": created_at}
            for seq, etype, payload_json, created_at in rows
        ]


def _where(task_id: str, types: tuple, since: int, match: dict | None) -> tuple[str, list]:
    sql, params = ["task_id=?"], [task_id]
    if types:
        sql.append(f"type IN ({','.join('?' * len(types))})")
        params += types
    if since >= 0:
        sql.append("seq>?")
        params.append(since)
    for key, value in (match or {}).items():
        sql.append("json_extract(payload_json, ?)=?")
        params += ["$." + key, value]
    return " AND ".join(sql), params
