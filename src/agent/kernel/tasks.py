from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass

from .events import EventLog
from .types import Budget, TaskContract, TaskStatus


@dataclass
class Task:
    id: str
    parent_id: str | None
    contract: TaskContract
    status: TaskStatus
    budget: Budget
    origin: str = "local"
    charged_to: float | None = None  # wall time up to here is on the budget; None while no run has it

    @property
    def goal(self) -> str:
        return self.contract.goal


def new_task_id() -> str:
    return "t_" + uuid.uuid4().hex[:16]


def create_task(
    conn: sqlite3.Connection,
    log: EventLog,
    contract: TaskContract,
    budget: Budget,
    parent_id: str | None = None,
    task_id: str | None = None,
    origin: str = "local",
    status: TaskStatus = TaskStatus.PENDING,
) -> Task:
    from ..assure.schema import refusal

    if why := refusal(contract.success_criterion, contract.output_schema):
        raise ValueError(why)
    task_id = task_id or new_task_id()
    now = time.time()
    if parent_id:
        row = conn.execute(
            "SELECT origin FROM tasks WHERE id=?", (parent_id,)
        ).fetchone()
        if row and row[0] and row[0] != "local":
            origin = row[0]
    conn.execute(
        """INSERT INTO tasks(id, parent_id, contract_json, status, budget_json,
                             origin, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            task_id,
            parent_id,
            contract.model_dump_json(),
            status.value,
            budget.model_dump_json(),
            origin,
            now,
            now,
        ),
    )
    if conn.isolation_level is not None:
        conn.commit()
    log.append(
        task_id,
        "task.created",
        {"contract": json.loads(contract.model_dump_json()),
         "parent_id": parent_id, "origin": origin},
    )
    return Task(task_id, parent_id, contract, status, budget, origin)


def load_task(conn: sqlite3.Connection, task_id: str) -> Task:
    row = conn.execute(
        """SELECT id, parent_id, contract_json, status, budget_json, origin
           FROM tasks WHERE id=?""",
        (task_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"no such task: {task_id}")
    return Task(
        id=row[0],
        parent_id=row[1],
        contract=TaskContract.model_validate_json(row[2]),
        status=TaskStatus(row[3]),
        budget=Budget.model_validate_json(row[4]),
        origin=row[5] or "local",
    )


def set_status(
    conn: sqlite3.Connection,
    log: EventLog,
    task: Task,
    status: TaskStatus,
    reason: str = "",
) -> None:
    task.status = status
    conn.execute(
        "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
        (status.value, time.time(), task.id),
    )
    conn.commit()
    log.append(
        task.id, "task.status_changed", {"status": status.value, "reason": reason}
    )


def spend(conn: sqlite3.Connection, log: EventLog, task: Task, seconds: float) -> None:
    conn.execute(
        "UPDATE tasks SET budget_json=json_set(json_remove(budget_json, '$.spent_usd'), '$.spent_seconds', "
        "COALESCE(json_extract(budget_json, '$.spent_seconds'), 0) + ?), updated_at=? WHERE id=?",
        (seconds, time.time(), task.id),
    )
    conn.commit()
    row = conn.execute("SELECT budget_json FROM tasks WHERE id=?", (task.id,)).fetchone()
    task.budget = Budget.model_validate_json(row[0])
    log.append(task.id, "task.budget_spent", {"seconds": round(seconds, 3)})


def charge(conn: sqlite3.Connection, log: EventLog, task: Task) -> None:
    if task.charged_to is None:
        return
    now = time.time()
    seconds, task.charged_to = now - task.charged_to, now
    if seconds > 0:
        spend(conn, log, task, seconds)


def reopen(conn: sqlite3.Connection, log: EventLog, task: Task, note: str, budget: Budget) -> Task:
    task.contract = task.contract.model_copy(update={"goal": f"{task.contract.goal}\n\n{note}"})
    task.budget = budget
    conn.execute("UPDATE tasks SET contract_json=?, budget_json=? WHERE id=?",
                 (task.contract.model_dump_json(), budget.model_dump_json(), task.id))
    log.append(task.id, "task.reopened", {"note": note, "budget": json.loads(budget.model_dump_json())})
    set_status(conn, log, task, TaskStatus.PENDING, "reopened")
    return task


SUPERSEDED = "superseded by steer"


def superseded(conn: sqlite3.Connection, task_id: str) -> bool:
    last = EventLog(conn).last(task_id, "task.status_changed")
    return last is not None and last["payload"].get("reason") == SUPERSEDED


def steer(conn: sqlite3.Connection, log: EventLog, task_id: str, correction: str) -> Task:
    parent = load_task(conn, task_id)
    log.append(task_id, "human.steered", {"correction": correction})
    contract = parent.contract.model_copy(update={"goal": parent.contract.goal + f"\n\n[steered] {correction}"})
    child = create_task(conn, log, contract, parent.budget.model_copy(), parent_id=task_id)
    if parent.status != TaskStatus.DONE:
        set_status(conn, log, parent, TaskStatus.PAUSED, SUPERSEDED)
    return child
