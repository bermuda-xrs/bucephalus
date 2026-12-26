from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..platform import current
from .db import chain_lock
from .events import EventLog, IntegrityError

WRITE_WAIT_S = 30.0


def _is_chain_hash(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


@contextmanager
def _only_writer(path: Path):
    # not a RunLock: that one also writes down who holds it, which takes far longer than the line itself
    with path.open("ab") as f:
        deadline = time.monotonic() + WRITE_WAIT_S
        while True:
            try:
                current.lock_file(f)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"another program has kept {path.name} for {WRITE_WAIT_S:.0f} seconds, so nothing was "
                                       "written. Close other Bucephalus programs that hang, then try again.") from e
            time.sleep(0.005)
        try:
            yield
        finally:
            current.unlock_file(f)


class Anchor:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()  # never emptied: another program may have made it and written its first line just now
        self._whole = 0  # the size of the file when it was last known to end with a whole line

    def record(self, task_id: str, head_hash: str) -> None:
        # Windows finds the end of the file and writes there in two steps, so two writers can land on the same place.
        # This lock is always the last one taken: nothing in here waits for the database.
        with _only_writer(self.path.with_name(self.path.name + ".lock")), self.path.open("ab") as f:
            # a look at the last byte is slow right after a write (virus scanners), so not after this program's own line
            cut_off = f.seek(0, os.SEEK_END) not in (0, self._whole) and self._cut_off()
            f.write(f"{os.linesep if cut_off else ''}{time.time()}\t{task_id}\t{head_hash}{os.linesep}".encode())
            f.flush()
            os.fsync(f.fileno())
            self._whole = f.tell()

    def _cut_off(self) -> bool:
        with self.path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"

    def _lines(self) -> list[tuple[str, str]]:
        lines = (line.split("\t") for line in self.path.read_text(encoding="utf-8").splitlines())
        return [(parts[1], parts[2]) for parts in lines if len(parts) == 3]

    def latest(self, task_id: str) -> str | None:
        return self.all_tasks().get(task_id)

    def latest_chain(self, task_id: str) -> str | None:
        return self.chain_heads().get(task_id)

    def chain_heads(self) -> dict[str, str]:
        return {task_id: h for task_id, h in self._lines() if _is_chain_hash(h)}

    def all_tasks(self) -> dict[str, str]:
        return dict(self._lines())  # the last line of each counts


TOMBSTONE = "tombstone:"
REVOKED = "revoked"
ANCHOR_BEHIND = "anchor_behind"
ANCHOR_REWRITTEN = "anchor_rewritten"


def classify_anchor(conn: sqlite3.Connection, log: EventLog, anchor: Anchor,
                    task_id: str) -> str | None:
    return _classify(conn, log, task_id, anchor.latest_chain(task_id))


def _classify(conn: sqlite3.Connection, log: EventLog, task_id: str,
              anchored: str | None) -> str | None:
    if not anchored:
        return None
    if log.head(task_id) == anchored:
        return None
    still_present = log.select("1", "WHERE task_id = ? AND hash = ? LIMIT 1", (task_id, anchored))
    return ANCHOR_BEHIND if still_present else ANCHOR_REWRITTEN


def resume(
    conn: sqlite3.Connection, task_id: str, log: EventLog, anchor: Anchor
) -> None:
    if not _exists(conn, task_id):
        raise KeyError(f"no such task: {task_id}")
    ok, bad_seq = log.verify(task_id)
    if not ok:
        try:
            log.append(
                task_id, "integrity.halt", {"reason": "chain_break", "seq": bad_seq}
            )
        except Exception:  # noqa: BLE001
            pass
        raise IntegrityError(f"Chain broken at seq {bad_seq}")

    db_head = log.head(task_id)
    anchored = anchor.latest_chain(task_id)
    if classify_anchor(conn, log, anchor, task_id) == ANCHOR_REWRITTEN:
        raise IntegrityError(
            f"Head does not match anchor and the anchored hash is GONE from "
            f"the log — history was rewritten "
            f"(db={str(db_head)[:12]}, anchor={str(anchored)[:12]})"
        )


def checkpoint(log: EventLog, anchor: Anchor, task_id: str) -> None:
    head = log.head(task_id)
    if head:
        anchor.record(task_id, head)


def verify_memory(store) -> dict | None:
    from ..memory.store import INTACT, TAMPERED, check_fingerprint, read_settled
    from ..runlock import RunLockBusy

    state = check_fingerprint(store)
    if state != INTACT:
        try:
            state, _ = read_settled(store)
        except (RunLockBusy, OSError):
            pass
    if state == INTACT:
        return None
    detail = (
        "tier 1 memory does not match its last blessed fingerprint — the "
        "files were changed outside memory_write, memory_consolidate or "
        "`bucephalus memory`. Tier 1 is REFUSED on every task until this is "
        "resolved; tasks still run, without persistent memory. Inspect with "
        "`bucephalus memory`, then `bucephalus memory --accept` to bless the current "
        "state or `--forget` to remove entries."
    ) if state == TAMPERED else (
        "tier 1 memory has content but no blessed fingerprint. Either it "
        "predates the anchor record or it was placed there by something that "
        "did not go through the write path; both are handled as tampering, "
        "because text that cannot be accounted for still goes into every "
        "future prompt. `bucephalus memory --accept` to bless it."
    )
    return {"task_id": "__memory__", "severity": "critical", "detail": detail}


def _known(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM tasks").fetchall()}


def _exists(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is not None


def _unfinished_removal(conn: sqlite3.Connection, anchor: Anchor, task_id: str) -> bool:
    with chain_lock(conn):  # a removal that is going on now ends first
        return _exists(conn, task_id) and anchor.latest(TOMBSTONE + task_id) != REVOKED


def _removed(conn: sqlite3.Connection) -> dict[str, str]:
    try:  # a record from before removals has no table; this check never migrates what it reads
        rows = conn.execute("SELECT CAST(task_id AS BLOB), CAST(head AS BLOB) FROM task_tombstones "
                            "WHERE typeof(task_id)='text' AND typeof(head)='text'").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {t.decode("utf-8", "surrogateescape"): h.decode("utf-8", "surrogateescape") for t, h in rows}


def _gone(anchored: dict[str, str], removed: dict[str, str], task_id: str) -> dict:
    last = anchored.get(TOMBSTONE + task_id)
    if last and last != REVOKED and removed.get(task_id) == last:
        return {"task_id": task_id, "severity": "info",
                "detail": f"removed on purpose from the console; the anchor holds its last hash "
                          f"({last[:12]}) and nothing of its content"}
    if task_id not in anchored:
        return {"task_id": task_id, "severity": "critical",
                "detail": "the task and its record disappeared during this check, and nothing says that it was removed on purpose"}
    return {"task_id": task_id, "severity": "critical",
            "detail": "the anchor has a checkpoint for this task and the "
                      "database has no record of it - deleted after it "
                      "was checkpointed"}


def _last_links(conn: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    # one question for all tasks. As bytes, like verify_from: one unreadable text would stop the whole reading
    rows = conn.execute("SELECT t.id, e.seq, CAST(e.hash AS BLOB) FROM tasks t JOIN events e ON e.id = "
                        "(SELECT id FROM events WHERE task_id = t.id ORDER BY seq DESC LIMIT 1) "
                        "WHERE typeof(e.seq)='integer' AND typeof(e.hash)='text'").fetchall()
    return {task_id: (seq, h.decode("latin-1")) for task_id, seq, h in rows}


def verify_all(conn: sqlite3.Connection, log: EventLog, anchor: Anchor,
               memory=None, seen: dict | None = None) -> list[dict]:
    # seen holds the last link found good for each task; with it, only what came after is read
    findings, seen = [], {} if seen is None else seen
    if memory is not None:
        found = verify_memory(memory)
        if found:
            findings.append(found)
    known = _known(conn)
    marked = anchor.all_tasks()
    for task_id in sorted(t[len(TOMBSTONE):] for t in marked if t.startswith(TOMBSTONE)):
        if task_id in known and marked[TOMBSTONE + task_id] != REVOKED and _unfinished_removal(conn, anchor, task_id):
            findings.append({"task_id": task_id, "severity": "info",
                             "detail": "a removal of this task did not finish; it is still here, so delete it again"})
    if missing := {t for t in marked if t not in known and not t.startswith((TOMBSTONE, "plan:", "schedule:"))}:
        missing -= _known(conn)  # made since the first look
        anchored, removed = anchor.all_tasks(), _removed(conn)  # read now, after they were seen to be gone
        findings += [_gone(anchored, removed, t) for t in sorted(missing)]
    from ..schedule import seal

    try:  # a record from before schedules has no table; this check never migrates what it reads
        rows = conn.execute("SELECT id, spec, contract_json, budget_json FROM schedules "
                            "WHERE removed_at IS NULL").fetchall()
    except sqlite3.OperationalError:
        rows = []
    sealed, heads = anchor.all_tasks() if rows else {}, anchor.chain_heads()
    for r in rows:
        s = dict(zip(("id", "spec", "contract_json", "budget_json"), r))
        anchored = sealed.get(f"schedule:{s['id']}")
        if not anchored:
            findings.append({"task_id": f"schedule:{s['id']}", "severity": "info",
                             "detail": f"schedule {s['id']} has no seal, so it will not fire; "
                                       "remove it and add it again if it is yours"})
        elif anchored != seal(s):
            findings.append({"task_id": f"schedule:{s['id']}", "severity": "critical",
                             "detail": f"schedule {s['id']} changed since it was created, so it will not fire; "
                                       "remove it and add it again if the change is yours"})
    last = _last_links(conn) if seen else {}
    for task_id in sorted(known):
        if (link := seen.get(task_id)) and last.get(task_id) == link and heads.get(task_id, link[1]) == link[1]:
            continue  # its last record is still the one found good, and the anchor names no other
        bad, link = log.verify_from(task_id, seen.get(task_id))
        seen[task_id] = link
        state = None if bad is not None else _classify(conn, log, task_id, heads.get(task_id))
        if (bad is not None or link is None or state == ANCHOR_REWRITTEN) and not _exists(conn, task_id):
            findings.append(_gone(anchor.all_tasks(), _removed(conn), task_id))
            continue
        if bad is not None:
            findings.append(
                {"task_id": task_id, "severity": "critical", "detail": f"chain break at seq {bad}"}
            )
            continue
        if state == ANCHOR_REWRITTEN:
            findings.append(
                {
                    "task_id": task_id,
                    "severity": "critical",
                    "detail": ("head does not match anchor and the anchored "
                               "hash is GONE from the log — history rewritten"),
                }
            )
        elif state == ANCHOR_BEHIND:
            findings.append(
                {
                    "task_id": task_id,
                    "severity": "info",
                    "detail": ("anchor is behind the head; the anchored hash "
                               "is still in the chain, so nothing was "
                               "rewritten. The task ran past its last "
                               "checkpoint"),
                }
            )
    return findings


def critical(findings: list[dict]) -> list[dict]:
    return [f for f in findings if f.get("severity") == "critical"]
