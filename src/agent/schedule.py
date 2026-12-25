from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from .kernel.asks import to_resume
from .kernel.db import chain_lock, transaction
from .kernel.events import EventLog
from .kernel.tasks import create_task, superseded
from .kernel.types import Budget, TaskContract
from .security.origin import SCHEDULE
from .shown import short

GRACE_S = 120
MAX_SCAN = 10_000
HORIZON_DAYS = 366 * 8
MAX_SHIFT_S = 7200
UNSEALED = ("it has no seal, or it changed since it was created, so it will not run; "
            "if it is yours, remove it and add it again")


class CronError(ValueError):
    pass


class Busy(RuntimeError):
    pass


_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_NAMES = ("minute", "hour", "day-of-month", "month", "day-of-week")


def _field(text: str, i: int) -> frozenset:
    lo, hi = _BOUNDS[i]
    out: set[int] = set()
    for part in text.split(","):
        body, _, step_s = part.partition("/")
        try:
            step = int(step_s) if step_s else 1
            if body == "*":
                a, b = lo, hi
            elif "-" in body:
                a, b = (int(x) for x in body.split("-", 1))
            else:
                a = int(body)
                b = hi if step_s else a
        except ValueError:
            raise CronError(f"{_NAMES[i]} field {text!r} is not a cron field") from None
        if step < 1 or not (lo <= a <= b <= hi):
            raise CronError(f"{_NAMES[i]} field {text!r} is outside {lo}-{hi}")
        out.update(range(a, b + 1, step))
    if i == 4:
        out = {0 if v == 7 else v for v in out}
    return frozenset(out)


@dataclass(frozen=True)
class Cron:
    spec: str
    minute: frozenset
    hour: frozenset
    dom: frozenset
    month: frozenset
    dow: frozenset
    dom_any: bool
    dow_any: bool

    @classmethod
    def parse(cls, spec: str) -> "Cron":
        parts = spec.split()
        if len(parts) != 5:
            raise CronError(f"{spec!r}: a cron spec has five fields - minute "
                            "hour day-of-month month day-of-week")
        fields = [_field(p, i) for i, p in enumerate(parts)]
        return cls(spec, *fields, dom_any=parts[2] == "*", dow_any=parts[4] == "*")

    def _day_ok(self, d: datetime) -> bool:
        dom = d.day in self.dom
        dow = (d.isoweekday() % 7) in self.dow
        if self.dom_any or self.dow_any:
            return dom and dow
        return dom or dow

    # the slots of the hour that a clock change repeats: only a job that runs every hour runs in it twice
    def _repeated(self, after: float, until: float) -> list[float]:
        a, b = datetime.fromtimestamp(after), datetime.fromtimestamp(until)
        if len(self.hour) < 24 or (not a.fold and (b - a).total_seconds() == until - after):
            return []
        out, e = [], after // 60 * 60 + 60
        while e <= until:
            d = datetime.fromtimestamp(e)
            if d.fold and d.minute in self.minute and d.month in self.month and self._day_ok(d):
                out.append(e)
            e += 60
        return out

    def next_after(self, t: float) -> float:
        e = self._next_on_the_clock(t)
        return next(iter(self._repeated(t, min(e, t + MAX_SHIFT_S))), e)

    def last_at_or_before(self, t: float, floor: float) -> float | None:
        e = self._last_on_the_clock(t, floor)
        base = floor - 1 if e is None else e
        return max(self._repeated(base, min(t, base + MAX_SHIFT_S)), default=e)

    def _next_on_the_clock(self, t: float) -> float:
        # a time in the hour that spring skips comes later than the clock says, so the search starts before t
        d = (datetime.fromtimestamp(t).replace(second=0, microsecond=0)
             + timedelta(minutes=1) - timedelta(seconds=MAX_SHIFT_S))
        end = d + timedelta(days=HORIZON_DAYS)
        while d < end:
            if d.month not in self.month:
                d = (d.replace(day=1, hour=0, minute=0)
                     + timedelta(days=32)).replace(day=1)
            elif not self._day_ok(d):
                d = d.replace(hour=0, minute=0) + timedelta(days=1)
            elif d.hour not in self.hour:
                d = d.replace(minute=0) + timedelta(hours=1)
            elif d.minute not in self.minute:
                d += timedelta(minutes=1)
            else:
                e = d.timestamp()
                if e > t:
                    return e
                d += timedelta(minutes=1)
        raise CronError(f"{self.spec!r} never fires")

    def _last_on_the_clock(self, t: float, floor: float) -> float | None:
        d = datetime.fromtimestamp(t).replace(second=0, microsecond=0)
        if d.fold:  # the first pass of this hour got further than the clock shows now
            d += timedelta(seconds=MAX_SHIFT_S)
        stop = datetime.fromtimestamp(floor).replace(second=0, microsecond=0) - timedelta(seconds=MAX_SHIFT_S)
        while d >= stop:
            if d.month not in self.month:
                d = d.replace(day=1, hour=0, minute=0) - timedelta(minutes=1)
            elif not self._day_ok(d):
                d = d.replace(hour=0, minute=0) - timedelta(minutes=1)
            elif d.hour not in self.hour:
                d = d.replace(minute=0) - timedelta(minutes=1)
            elif d.minute not in self.minute:
                d -= timedelta(minutes=1)
            else:
                e = d.timestamp()
                if floor <= e <= t:
                    return e
                d -= timedelta(minutes=1)
        return None


_SCOLS = ("id", "spec", "contract_json", "budget_json", "created_at", "paused_at")


def seal(s: dict) -> str:
    return hashlib.sha256(f"{s['spec']}\n{s['contract_json']}\n{s['budget_json']}".encode()).hexdigest()


def _insert(conn: sqlite3.Connection, spec: str, contract: TaskContract, budget: Budget,
            now: float, paused_at: float | None = None) -> str:
    Cron.parse(spec).next_after(now)
    sid = "c_" + uuid.uuid4().hex[:12]
    conn.execute(
        """INSERT INTO schedules(id, spec, contract_json, budget_json,
                                 created_at, removed_at, paused_at)
           VALUES (?,?,?,?,?,NULL,?)""",
        (sid, spec, contract.model_dump_json(), budget.model_dump_json(), now, paused_at))
    return sid


# before the commit: a crash in between leaves a seal without a schedule, never a schedule without a seal
def _seal_in(conn: sqlite3.Connection, anchor, sid: str) -> None:
    anchor.record(f"schedule:{sid}", seal(get(conn, sid)))


def add(conn: sqlite3.Connection, spec: str, contract: TaskContract,
        budget: Budget, *, anchor, now: float | None = None) -> str:
    with transaction(conn) as w:
        sid = _insert(w, spec, contract, budget, time.time() if now is None else now)
        _seal_in(w, anchor, sid)
    return sid


def replace(conn: sqlite3.Connection, sid: str, spec: str, contract: TaskContract,
            budget: Budget, *, anchor, now: float | None = None) -> str | None:
    with transaction(conn) as w:
        old = next((x for x in active(w) if x["id"] == sid), None)
        if old is None:
            return None
        new = _insert(w, spec, contract, budget, time.time() if now is None else now, old["paused_at"])
        w.execute("UPDATE schedules SET removed_at=? WHERE id=?", (time.time(), sid))
        _seal_in(w, anchor, new)
    return new


def pause(conn: sqlite3.Connection, sid: str) -> bool:
    cur = conn.execute("UPDATE schedules SET paused_at=? WHERE id=? AND removed_at IS NULL AND paused_at IS NULL",
                       (time.time(), sid))
    conn.commit()
    return cur.rowcount == 1


def resume(conn: sqlite3.Connection, sid: str) -> bool:
    cur = conn.execute("UPDATE schedules SET paused_at=NULL WHERE id=? AND removed_at IS NULL "
                       "AND paused_at IS NOT NULL", (sid,))
    conn.commit()
    return cur.rowcount == 1


def remove(conn: sqlite3.Connection, sid: str) -> bool:
    cur = conn.execute(
        "UPDATE schedules SET removed_at=? WHERE id=? AND removed_at IS NULL",
        (time.time(), sid))
    conn.commit()
    return cur.rowcount == 1


def active(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        f"""SELECT {', '.join(_SCOLS)} FROM schedules WHERE removed_at IS NULL
            ORDER BY created_at, rowid""").fetchall()
    return [dict(zip(_SCOLS, r)) for r in rows]


def get(conn: sqlite3.Connection, sid: str) -> dict | None:
    r = conn.execute(f"SELECT {', '.join(_SCOLS)} FROM schedules WHERE id=?",
                     (sid,)).fetchone()
    return dict(zip(_SCOLS, r)) if r else None


def _last(conn: sqlite3.Connection, s: dict) -> float:
    r = conn.execute(
        "SELECT MAX(occurrence) FROM schedule_firings WHERE schedule_id=?",
        (s["id"],)).fetchone()
    return float(r[0]) if r and r[0] is not None else float(s["created_at"])


def next_fire(conn: sqlite3.Connection, s: dict) -> float | None:
    try:
        return Cron.parse(s["spec"]).next_after(_last(conn, s))
    except CronError:
        return None


def claim(conn: sqlite3.Connection, sid: str, occurrence: float, outcome: str,
          detail: dict | None = None) -> bool:
    try:
        conn.execute(
            """INSERT INTO schedule_firings(schedule_id, occurrence, outcome,
                                            task_id, detail_json, recorded_at)
               VALUES (?,?,?,NULL,?,?)""",
            (sid, int(occurrence), outcome,
             json.dumps(detail or {}, sort_keys=True), time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def _unfinished(conn: sqlite3.Connection, sid: str) -> bool:
    r = conn.execute(
        """SELECT t.id FROM schedule_firings f JOIN tasks t ON t.id = f.task_id
           WHERE f.schedule_id=? AND f.outcome='fired'
           ORDER BY f.occurrence DESC LIMIT 1""", (sid,)).fetchone()
    return bool(r) and _open(conn, r[0])


def _open(conn: sqlite3.Connection, task_id: str) -> bool:
    status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
    if status in ("pending", "running", "paused") and not superseded(conn, task_id):
        return True
    steered = EventLog(conn).last(task_id, "human.steered")
    row = steered and conn.execute("SELECT id FROM tasks WHERE parent_id=? AND created_at>=? ORDER BY created_at, rowid LIMIT 1",
                                   (task_id, steered["created_at"])).fetchone()
    return bool(row) and _open(conn, row[0])


def _count(cron: Cron, a: float, b: float) -> int:
    n, o = 0, a
    while o <= b and n < MAX_SCAN:
        n += 1
        o = cron.next_after(o)
    return n


def _measuring(ctx) -> dict | None:
    from .runlock import lock_status, measurement_lock_path

    st = lock_status(measurement_lock_path(ctx.config.root))
    return st if st.get("held") else None


def tick(ctx, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    out: list[dict] = []
    busy = _measuring(ctx)
    for s in active(ctx.conn):
        try:
            cron = Cron.parse(s["spec"])
            first = cron.next_after(_last(ctx.conn, s))
        except CronError as e:
            if _stop(ctx, s, str(e)):
                out.append({"schedule_id": s["id"], "action": "invalid", "error": str(e)})
            continue
        latest = cron.last_at_or_before(now, first) if first <= now else None
        if latest is None:
            continue
        fire_at = latest if now - latest <= GRACE_S else None
        reason = "passed while nothing was watching"
        if s["paused_at"]:
            fire_at, reason = None, "paused"
        if fire_at is not None and busy:
            fire_at, reason = None, (f"a measurement is running ({busy.get('label')}, "
                                     f"PID {busy.get('pid')})")
        if fire_at is not None and _unfinished(ctx.conn, s["id"]):
            fire_at, reason = None, "previous run unfinished"
        until = (latest if fire_at is None
                 else cron.last_at_or_before(latest - 60, first))
        if until is not None:
            n = _count(cron, first, until)
            detail = {"from": int(first), "count": n, "reason": reason}
            if claim(ctx.conn, s["id"], until, "missed", detail):
                out.append({"schedule_id": s["id"], "action": "missed",
                            "from": first, "until": until, "count": n,
                            "reason": reason})
        if fire_at is not None:
            out.append(_fire(ctx, s, fire_at, now))
    return out


def sealed(anchor, s: dict) -> bool:
    return anchor.latest(f"schedule:{s['id']}") == seal(s)


def _stop(ctx, s: dict, why: str) -> bool:
    from .retries import notice

    if not pause(ctx.conn, s["id"]):
        return False
    notice(ctx, None, "schedule", {"schedule_id": s["id"], "text": f"The schedule {s['id']} is paused: {why}"})
    return True


def run_now(ctx, sid: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    s = next((x for x in active(ctx.conn) if x["id"] == sid), None)
    if s is None:
        raise LookupError(sid)
    if _unfinished(ctx.conn, sid):
        raise Busy("its previous run has not finished")
    cron = Cron.parse(s["spec"])
    first = cron.next_after(_last(ctx.conn, s))
    until = cron.last_at_or_before(now - 1, first) if first < now else None
    if until is not None:
        claim(ctx.conn, sid, until, "missed",
              {"from": int(first), "count": _count(cron, first, until), "reason": "run by hand instead"})
    out = _fire(ctx, s, int(now), now)
    if out["action"] == "already_claimed":
        raise Busy("it was started a moment ago")
    return out


def _fire(ctx, s: dict, occurrence: float, now: float) -> dict:
    late = round(now - occurrence, 1)
    if not sealed(ctx.anchor, s):
        claim(ctx.conn, s["id"], occurrence, "tampered", {"seal": seal(s)[:16]})
        _stop(ctx, s, UNSEALED)
        return {"schedule_id": s["id"], "action": "tampered", "occurrence": occurrence, "error": UNSEALED}
    try:
        contract, budget = TaskContract.model_validate_json(s["contract_json"]), Budget.model_validate_json(s["budget_json"])
        with chain_lock(), transaction(ctx.conn) as w:
            if _unfinished(w, s["id"]) or not claim(w, s["id"], occurrence, "fired", {"late_s": late}):
                return {"schedule_id": s["id"], "action": "already_claimed",
                        "occurrence": occurrence}
            log = EventLog(w)
            task = create_task(w, log, contract, budget, origin=SCHEDULE)
            w.execute(
                "UPDATE schedule_firings SET task_id=? WHERE schedule_id=? AND occurrence=?",
                (task.id, s["id"], int(occurrence)))
            log.append(task.id, "schedule.fired",
                       {"schedule_id": s["id"], "spec": s["spec"],
                        "occurrence": int(occurrence), "late_s": late})
    except ValueError as e:
        _stop(ctx, s, f"no task can be made from it: {e}")
        return {"schedule_id": s["id"], "action": "invalid", "error": str(e)}
    return {"schedule_id": s["id"], "action": "fired",
            "occurrence": occurrence, "task_id": task.id}


def runnable(conn: sqlite3.Connection) -> list[str]:
    answered = to_resume(conn, SCHEDULE)
    rows = conn.execute(
        f"""SELECT id, created_at FROM tasks WHERE origin=? AND status='pending'
           UNION
           SELECT id, created_at FROM tasks WHERE id IN ({','.join('?' * len(answered))})
           UNION
           SELECT t.id, t.created_at FROM tasks t JOIN schedule_firings f ON f.task_id = t.id
           WHERE t.status='running'
           ORDER BY 2, 1""", (SCHEDULE, *answered)).fetchall()
    return [r[0] for r in rows]


def _due(conn: sqlite3.Connection) -> list[str]:
    from .plan.board import unfinished

    return list(dict.fromkeys(runnable(conn) + unfinished(conn)))


def _run_one(ctx, tid: str) -> dict | None:
    from .execute.loop import run_task
    from .runlock import RunLockBusy

    try:
        # a run that is alive holds the lock; one that another scheduler ended in the meantime is not due any more
        r = run_task(ctx, tid, due=lambda: tid in _due(ctx.conn))
    except RunLockBusy:
        return None
    except Exception as e:  # noqa: BLE001
        return {"task_id": tid, "status": "error", "error": f"{type(e).__name__}: {e}"}
    if r.status == "not_due":
        return None
    entry = {"task_id": tid, "status": r.status}
    if r.status == "paused" and r.approval_id:
        entry["notification"] = notify_parked(ctx, tid, r.approval_id)
    return entry


def run_due(ctx) -> list[dict]:
    if _measuring(ctx):
        return []
    return [r for tid in _due(ctx.conn) if (r := _run_one(ctx, tid)) is not None]


def _run_apart(ctx, tid: str, report) -> None:
    from .context import AgentContext

    own = AgentContext(ctx.config, backends=ctx.backends)
    try:
        if (r := _run_one(own, tid)) is not None:
            report(r)
    finally:
        own.close()


def notify_parked(ctx, task_id: str, approval_id: str) -> str:
    r = ctx.conn.execute(
        """SELECT id FROM notifications
           WHERE kind='parked' AND json_extract(detail_json,'$.approval_id')=?""",
        (approval_id,)).fetchone()
    if r:
        return r[0]
    # looked up by its own id: it can belong to a child of this task
    a = next((x for x in ctx.pending_approvals() if x["id"] == approval_id), {})
    detail = {"approval_id": approval_id, "tool": a.get("tool", "?"),
              "preview": a.get("preview", ""), "reason": a.get("reason", "")}
    nid = "n_" + uuid.uuid4().hex[:12]
    ctx.conn.execute(
        """INSERT INTO notifications(id, task_id, kind, detail_json, created_at,
                                     seen_at)
           VALUES (?,?,?,?,?,NULL)""",
        (nid, task_id, "parked", json.dumps(detail, sort_keys=True), time.time()))
    ctx.conn.commit()
    ctx.log.append(task_id, "notification.raised", {"notification_id": nid, **detail})
    return nid


def notifications(conn: sqlite3.Connection, unseen_only: bool = True) -> list[dict]:
    q = ("SELECT id, task_id, kind, detail_json, created_at FROM notifications WHERE created_at <= :now "
         "AND NOT (kind='github.more' AND json_extract(detail_json,'$.hour') + 3600 > :now)")
    if unseen_only:
        q += " AND seen_at IS NULL"
    return [{"id": r[0], "task_id": r[1], "kind": r[2],
             "detail": json.loads(r[3]), "created_at": r[4]}
            for r in conn.execute(q + " ORDER BY created_at, rowid", {"now": time.time()}).fetchall()]


def mark_seen(conn: sqlite3.Connection, ids: list[str]) -> None:
    conn.executemany("UPDATE notifications SET seen_at=? WHERE id=?",
                     [(time.time(), i) for i in ids])
    conn.commit()


def supervise(ctx, tick_s: float = 30.0, once: bool = False, report=print) -> None:
    runs: dict[str, threading.Thread] = {}
    while True:
        for r in tick(ctx):
            report(r)
        if once:
            for r in run_due(ctx):
                report(r)
            return
        runs = {tid: th for tid, th in runs.items() if th.is_alive()}
        for tid in [] if _measuring(ctx) else _due(ctx.conn):
            if tid not in runs:
                runs[tid] = threading.Thread(target=_run_apart, args=(ctx, tid, report), name=f"run-{tid}", daemon=True)
                runs[tid].start()
        time.sleep(tick_s)


def _when(t: float | None) -> str:
    return "never" if t is None else time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def cmd_schedule(ctx, args, console) -> int:
    if args.action == "add":
        if not args.spec or not args.goal:
            console.print('usage: bucephalus schedule add "<cron>" "<goal>"')
            return 2
        lim = ctx.config.limits
        try:
            sid = add(ctx.conn, args.spec,
                            TaskContract(goal=args.goal,
                                         artifact_scope=args.scope or ["work"]),
                            Budget(usd=lim.default_task_budget_usd if args.budget_usd is None else args.budget_usd,
                                   seconds=args.budget_seconds
                                   or lim.default_task_budget_seconds), anchor=ctx.anchor)
        except CronError as e:
            console.print(str(e), markup=False)
            return 2
        console.print(f"{sid}  {args.spec}  next {_when(next_fire(ctx.conn, get(ctx.conn, sid)))}")
        return 0
    if args.action == "remove":
        ok = remove(ctx.conn, args.id or "")
        console.print("removed" if ok else "no such active schedule")
        return 0 if ok else 1
    if args.action in ("pause", "resume"):
        ok = (pause if args.action == "pause" else resume)(ctx.conn, args.id or "")
        console.print(f"{args.action}d" if ok else f"no active schedule to {args.action}")
        return 0 if ok else 1
    if args.action == "run":
        try:
            out = run_now(ctx, args.id or "")
        except LookupError:
            console.print("no such active schedule")
            return 1
        except Busy as e:
            console.print(str(e))
            return 1
        if "error" in out:
            console.print(f"not run: {out['error']}", markup=False)
            return 1
        console.print(f"fired {out['task_id']}; `bucephalus supervise` runs it")
        return 0
    rows = active(ctx.conn)
    if not rows:
        console.print("no schedules")
    for s in rows:
        goal = json.loads(s["contract_json"])["goal"]
        console.print(f"{s['id']}  {s['spec']:<16} next {_when(next_fire(ctx.conn, s))}  {short(goal, 50)}")
    return 0


def cmd_supervise(ctx, args, console) -> int:
    console.print(f"supervising {len(active(ctx.conn))} schedule(s), "
                  f"waking every {args.tick:g}s")
    supervise(ctx, tick_s=args.tick, once=args.once,
              report=lambda r: console.print(r))
    return 0


def cmd_notifications(ctx, args, console) -> int:
    from rich.text import Text

    from .github.notify import line

    rows = notifications(ctx.conn, unseen_only=not args.all)
    if not rows:
        console.print("nothing new")
    for n in rows:
        d = n["detail"]
        if (told := line(n) or (f"{n['id']}  {n['kind']}  {(n['task_id'] or '')[:12]}  {d['text']}" if "text" in d else None)) is not None:
            console.print(Text(told))
            continue
        console.print(f"{n['id']}  {n['kind']:<7} {n['task_id'][:12]}  "
                      f"{d.get('tool', '')}  {short(d.get('preview', ''), 60)}  "
                      f"-> bucephalus approvals --decide {d.get('approval_id', '')} --yes (or --no)")
    if args.seen:
        mark_seen(ctx.conn, [n["id"] for n in rows])
    return 0


def register(sub) -> None:
    sc = sub.add_parser("schedule", help="add, list, remove, pause, resume or run a scheduled task now")
    sc.add_argument("action", choices=["add", "list", "remove", "pause", "resume", "run"])
    sc.add_argument("spec", nargs="?",
                    help="cron: minute hour day-of-month month day-of-week")
    sc.add_argument("goal", nargs="?")
    sc.add_argument("--id")
    sc.add_argument("--scope", nargs="*")
    sc.add_argument("--budget-usd", type=float)
    sc.add_argument("--budget-seconds", type=int)
    sc.set_defaults(fn=cmd_schedule)

    sp = sub.add_parser("supervise", help="fire scheduled tasks as they fall due")
    sp.add_argument("--tick", type=float, default=30.0)
    sp.add_argument("--once", action="store_true", help="one wake, then exit")
    sp.set_defaults(fn=cmd_supervise)

    nt = sub.add_parser("notifications", help="what parked while nobody watched")
    nt.add_argument("--all", action="store_true")
    nt.add_argument("--seen", action="store_true", help="mark them seen")
    nt.set_defaults(fn=cmd_notifications)
