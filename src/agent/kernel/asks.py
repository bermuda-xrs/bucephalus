from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass

from .db import chain_lock, transaction
from .events import EventLog, canonical, sha256_hex

_ROW = "a.id, a.task_id, a.step_id, a.tool, a.args_json, a.preview, a.reason, a.asker"


@dataclass(frozen=True)
class Answer:
    id: str
    task_id: str
    step: int
    question: str
    args: dict
    approved: bool
    by: str | None
    asker: str
    sha256: str


def ask(conn, task_id: str, question: str, args: dict, preview: str, reason: str, *, step: int = 0,
        asker: str = "model") -> str:
    aid = "a_" + uuid.uuid4().hex[:12]
    row = (aid, task_id, str(step), question, json.dumps(args, default=str), preview, reason, asker)
    with chain_lock(), transaction(conn) as w:
        w.execute("INSERT INTO approvals(id, task_id, step_id, tool, args_json, preview, reason, asker, status, created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,'pending',?)", (*row, time.time()))
        log = EventLog(w)
        log.append(task_id, "approval.asked", {"approval_id": aid, "tool": question, "sha256": sha256_hex(canonical(row))})
    return aid


def decide(conn, approval_id: str, approve: bool, by: str) -> str | None:
    with chain_lock(), transaction(conn) as w:
        task_id, tool, status = w.execute("SELECT task_id, tool, status FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if status != "pending":
            return status
        w.execute("UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                  ("approved" if approve else "denied", time.time(), by, approval_id))
        log = EventLog(w)
        log.append(task_id, "human.approved" if approve else "human.denied",
                   {"approval_id": approval_id, "tool": tool, "by": by})
    return None


def answers(conn, task_id: str | None = None, *, asker: str | None = None, question: str | None = None,
            origin: str | None = None) -> list[Answer]:
    where, args = ["a.status IN ('approved', 'denied')", "a.consumed_at IS NULL"], []
    for col, v in (("a.task_id", task_id), ("a.asker", asker), ("a.tool", question), ("t.origin", origin)):
        if v is not None:
            where.append(f"{col}=?")
            args.append(v)
    rows = conn.execute(f"SELECT {_ROW}, a.status, a.decided_by "
                        "FROM approvals a JOIN tasks t ON t.id = a.task_id WHERE " + " AND ".join(where)
                        + " ORDER BY a.created_at, a.rowid", args).fetchall()
    return [Answer(r[0], r[1], int(r[2] or 0), r[3], json.loads(r[4]), status == "approved", by, r[7],
                   sha256_hex(canonical(r)))
            for *r, status, by in rows]


def owner(conn, task_id: str) -> str:
    log = EventLog(conn)
    while parent := conn.execute("SELECT parent_id FROM tasks WHERE id=?", (task_id,)).fetchone()[0]:
        last = log.last(parent, "delegation.paused", "delegation.closed", "task.rewound")
        if last is None or last["payload"].get("child_task_id") != task_id or last["type"] != "delegation.paused":
            break
        task_id = parent
    return task_id


def to_run(conn, task_id: str) -> str:
    # a delegated task goes on inside the one that waits for it, never on its own
    top, log = owner(conn, task_id), EventLog(conn)
    parent = conn.execute("SELECT parent_id FROM tasks WHERE id=?", (top,)).fetchone()[0]
    if parent is None or not log.has(parent, "delegation.opened", match={"child_task_id": top}):
        return top
    item = log.last(parent, "board.item_taken", "board.item_paused", "board.item_unpaused", match={"child": top})
    if item is not None and item["type"] == "board.item_paused":
        return parent
    return parent if conn.execute("SELECT 1 FROM tasks WHERE id=? AND status='running'", (parent,)).fetchone() else top


def to_resume(conn, origin: str) -> list[str]:
    ids = dict.fromkeys(to_run(conn, a.task_id) for a in answers(conn, origin=origin) if a.question not in ("pr_push", "pr_merge"))
    return [t for t in ids if conn.execute("SELECT 1 FROM tasks WHERE id=? AND status='paused'", (t,)).fetchone()]


def unusable(conn, a: Answer) -> str | None:
    log = EventLog(conn)
    asked = log.last(a.task_id, "approval.asked", match={"approval_id": a.id})
    if asked is None:
        return "it was asked for by an older version, which kept no record of what was shown"
    if asked["payload"]["sha256"] != a.sha256:
        return "it changed after it was asked for"
    said = log.last(a.task_id, "human.approved", "human.denied", match={"approval_id": a.id})
    if said is None or said["type"] != "human.approved":
        return "there is no record that a person approved it"
    if not log.verify(a.task_id)[0]:
        return "the record of this task does not verify"
    if conn.execute("SELECT 1 FROM approvals WHERE id=? AND status='approved' AND consumed_at IS NULL", (a.id,)).fetchone() is None:
        return "it was already used or withdrawn"
    return None


def consume(conn, a: Answer, outcome: str) -> bool:
    with chain_lock(), transaction(conn) as w:
        if not w.execute("UPDATE approvals SET consumed_at=? WHERE id=? AND consumed_at IS NULL", (time.time(), a.id)).rowcount:
            return False
        log = EventLog(w)
        log.append(a.task_id, "approval.consumed", {"approval_id": a.id, "tool": a.question,
                                                    "decision": "approved" if a.approved else "denied",
                                                    "outcome": outcome})
    return True


def withdraw(conn, task_id: str, question: str, statuses: tuple[str, ...] = ("pending",)) -> None:
    now = time.time()
    conn.execute(f"UPDATE approvals SET status='denied', decided_at=?, consumed_at=? WHERE task_id=? AND tool=? "
                 f"AND consumed_at IS NULL AND status IN ({','.join('?' * len(statuses))})",
                 (now, now, task_id, question, *statuses))
    conn.commit()
