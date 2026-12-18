from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass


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


def ask(conn, task_id: str, question: str, args: dict, preview: str, reason: str, *, step: int = 0,
        asker: str = "model") -> str:
    aid = "a_" + uuid.uuid4().hex[:12]
    conn.execute("INSERT INTO approvals(id, task_id, step_id, tool, args_json, preview, reason, status, created_at, "
                 "asker) VALUES (?,?,?,?,?,?,?,'pending',?,?)",
                 (aid, task_id, str(step), question, json.dumps(args, default=str), preview, reason, time.time(),
                  asker))
    conn.commit()
    return aid


def answers(conn, task_id: str | None = None, *, asker: str | None = None, question: str | None = None,
            origin: str | None = None) -> list[Answer]:
    where, args = ["a.status IN ('approved', 'denied')", "a.consumed_at IS NULL"], []
    for col, v in (("a.task_id", task_id), ("a.asker", asker), ("a.tool", question), ("t.origin", origin)):
        if v is not None:
            where.append(f"{col}=?")
            args.append(v)
    rows = conn.execute("SELECT a.id, a.task_id, a.step_id, a.tool, a.args_json, a.status, a.decided_by, a.asker "
                        "FROM approvals a JOIN tasks t ON t.id = a.task_id WHERE " + " AND ".join(where)
                        + " ORDER BY a.created_at, a.rowid", args).fetchall()
    return [Answer(aid, tid, int(step or 0), q, json.loads(a), status == "approved", by, who)
            for aid, tid, step, q, a, status, by, who in rows]


def consume(conn, log, a: Answer, outcome: str) -> None:
    conn.execute("UPDATE approvals SET consumed_at=? WHERE id=?", (time.time(), a.id))
    conn.commit()
    log.append(a.task_id, "approval.consumed", {"approval_id": a.id, "tool": a.question,
                                                "decision": "approved" if a.approved else "denied",
                                                "outcome": outcome})


def withdraw(conn, task_id: str, question: str, statuses: tuple[str, ...] = ("pending",)) -> None:
    now = time.time()
    conn.execute(f"UPDATE approvals SET status='denied', decided_at=?, consumed_at=? WHERE task_id=? AND tool=? "
                 f"AND consumed_at IS NULL AND status IN ({','.join('?' * len(statuses))})",
                 (now, now, task_id, question, *statuses))
    conn.commit()
