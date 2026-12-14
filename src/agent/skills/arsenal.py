from __future__ import annotations

import ast
import builtins
import json
import re
import secrets
import time

from ..kernel import search as search_mod
from ..kernel.events import sha256_hex
from ..kernel.types import Taint, join_taint

ID = re.compile(r"^ars_[0-9a-f]{12}$")
USABLE = ("verified", "promoted")
TEST_TIMEOUT_S = 30
# ponytail: fixed floor; tune when real use counts show how often code actions fail for reasons of their own
MIN_USES, MIN_SUCCESS_RATE = 5, 0.5
COLUMNS = ("id", "task_id", "code", "test", "signature", "description", "provenance_json", "taint", "cleared",
           "status", "skill_id", "uses", "successes", "created_at", "last_used_at")


class ImportRefused(RuntimeError):
    ...


def item_id(code: str) -> str:
    return "ars_" + sha256_hex(ast.dump(ast.parse(code)))[:12]


def isolated(ctx) -> bool:
    return bool(getattr(ctx.config, "isolate_retrieval", False))


def load(ctx, id: str) -> dict | None:  # noqa: A002
    row = ctx.conn.execute(f"SELECT {', '.join(COLUMNS)} FROM arsenal WHERE id=?", (id,)).fetchone()
    if row is None:
        return None
    d = dict(zip(COLUMNS, row))
    d["provenance"] = json.loads(d.pop("provenance_json"))
    d["cleared"] = bool(d["cleared"])
    if d["skill_id"] and ctx.conn.execute(
            "SELECT 1 FROM skills WHERE id=? AND status='promoted'", (d["skill_id"],)).fetchone():
        d["status"] = "promoted"
    d["importable"] = d["status"] in USABLE and (d["taint"] != Taint.UNTRUSTED.value or d["cleared"])
    return d


def save(ctx, task, code: str, test: str, signature: str, description: str, source_url: str = "") -> dict:
    from ..execute.sandbox import run_sandboxed
    from ..security.capabilities import task_state_paths

    for name, text in (("code", code), ("test", test)):
        try:
            compile(text, f"<{name}>", "exec")
        except SyntaxError as e:
            return {"ok": False, "error": f"{name} is not valid Python: {e.msg} at line {e.lineno}"}
    tracker = ctx.taint_tracker(task.id)
    taint = Taint.UNTRUSTED if source_url else tracker.taint_of(code)
    test_trusted = (not source_url and tracker.taint_of(test) != Taint.UNTRUSTED
                    and bool(_defined(code) & _used(test)))
    # ponytail: the sentinel stops an early exit passing as a pass; hostile code that reads its own script can
    # still forge it - the sandbox constrains a mistaken agent, not a hostile one (D32)
    sentinel = "ARSENAL-TEST-PASSED-" + secrets.token_hex(16)
    run = run_sandboxed(f"{code}\n\n{test}\n\nprint({sentinel!r})\n", timeout_s=TEST_TIMEOUT_S,
                        protected_paths=[str(p) for p in task_state_paths(ctx, task)])
    passed = run["returncode"] == 0 and sentinel in (run.get("stdout") or "")

    iid = item_id(code)
    prov = {"url": source_url} if source_url else {"task": task.id, "run": search_mod._session_of(ctx.conn, task.id)}
    old = load(ctx, iid)
    if old is None:
        ctx.conn.execute(
            """INSERT INTO arsenal(id, task_id, code, test, signature, description, provenance_json, taint,
                                   cleared, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (iid, task.id, code, test, signature, description, json.dumps([prov]), taint.value,
             int(passed and test_trusted), "verified" if passed else "draft", time.time()))
    else:
        provs = old["provenance"] + ([prov] if prov not in old["provenance"] else [])
        taint = join_taint(taint, Taint(old["taint"]))
        ctx.conn.execute(
            """UPDATE arsenal SET test=?, signature=?, description=?, provenance_json=?, taint=?, cleared=?,
                                  status=? WHERE id=?""",
            (test if passed else old["test"], signature, description, json.dumps(provs), taint.value,
             int(old["cleared"] or (passed and test_trusted)),
             "verified" if passed or old["status"] in USABLE else "draft", iid))
    ctx.conn.commit()
    search_mod.put(ctx.conn, "arsenal", iid, f"{signature}\n{description}",
                   source_url or f"task {task.id}", taint)
    item = load(ctx, iid)
    out = {"ok": True, "id": iid, "merged": old is not None, "test_passed": passed, "status": item["status"],
           "taint": item["taint"], "importable": item["importable"]}
    if not passed:
        out["test_output"] = ((run.get("stderr") or "") + (run.get("stdout") or ""))[-1500:]
    if item["status"] in USABLE and not item["importable"]:
        out["note"] = ("untrusted code: it cannot be imported until a test you write yourself, "
                       "not copied from where the code came from, passes")
    return out


def _defined(code: str) -> set[str]:
    out = set()
    for node in ast.parse(code).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out |= {t.id for x in targets for t in ast.walk(x) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)}
    return out - set(dir(builtins))


def _used(test: str) -> set[str]:
    return {n.id for n in ast.walk(ast.parse(test)) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def imported_ids(code: str) -> list[str] | None:
    ids, touched = [], False
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            for a in node.names:
                head, _, rest = a.name.partition(".")
                if head == "arsenal":
                    touched = True
                    if rest:
                        ids.append(rest.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            head, _, rest = node.module.partition(".")
            if head == "arsenal":
                touched = True
                ids += [rest.split(".")[0]] if rest else [a.name for a in node.names]
    return list(dict.fromkeys(ids)) if touched else None


def import_preamble(ctx, task, code: str) -> tuple[str, list[str]]:
    ids = imported_ids(code)
    if ids is None:
        return "", []
    if isolated(ctx):
        raise ImportRefused("the arsenal is disabled for measurement runs")
    items = {}
    for i in ids:
        item = load(ctx, i) if ID.match(i) else None
        if item is None:
            raise ImportRefused(f"no arsenal item {i!r}; arsenal_search lists them")
        if item["status"] not in USABLE:
            raise ImportRefused(f"arsenal item {i} is a draft: its own test has not passed")
        if not item["importable"]:
            raise ImportRefused(f"arsenal item {i} is untrusted code; a test written here must pass first")
        items[i] = item["code"]
        if item["taint"] == Taint.UNTRUSTED.value:
            ctx.taint_tracker(task.id).observe(item["code"], Taint.UNTRUSTED)
    return (
        "import sys as _ars_sys, types as _ars_types\n"
        "_ars = _ars_types.ModuleType('arsenal'); _ars.__path__ = []; _ars_sys.modules['arsenal'] = _ars\n"
        f"for _ars_n, _ars_c in {items!r}.items():\n"
        "    _ars_m = _ars_types.ModuleType('arsenal.' + _ars_n)\n"
        "    exec(compile(_ars_c, 'arsenal/' + _ars_n + '.py', 'exec'), _ars_m.__dict__)\n"
        "    _ars_sys.modules['arsenal.' + _ars_n] = _ars_m; setattr(_ars, _ars_n, _ars_m)\n"
    ), list(items)


def record_use(ctx, ids: list[str], ok: bool) -> None:
    for i in ids:
        ctx.conn.execute("UPDATE arsenal SET uses=uses+1, successes=successes+?, last_used_at=? WHERE id=?",
                         (int(ok), time.time(), i))
    ctx.conn.commit()


def decay(ctx, days: int = 30) -> list[dict]:
    cutoff, actions = time.time() - days * 86400, []
    for i, uses, successes, last in ctx.conn.execute(
            "SELECT id, uses, successes, coalesce(last_used_at, created_at) FROM arsenal "
            "WHERE status='verified'").fetchall():
        if last < cutoff:
            why = "unused"
        elif uses >= MIN_USES and successes / uses < MIN_SUCCESS_RATE:
            why = f"failing {successes / uses:.2f} over {uses} uses"
        else:
            continue
        ctx.conn.execute("UPDATE arsenal SET status='draft' WHERE id=?", (i,))
        actions.append({"skill": f"arsenal:{i}", "action": "demoted", "why": why})
    ctx.conn.commit()
    return actions


def to_skill(ctx, id: str) -> str:  # noqa: A002
    item = load(ctx, id)
    if item is None or not item["importable"]:
        raise ValueError(f"arsenal item {id} is not verified and trusted; only such an item can become a skill")
    if item["skill_id"]:
        return item["skill_id"]
    sid = ctx.skills.store(
        name=f"arsenal-{id}",
        body=f"# {item['signature']}\n{item['description']}\n\n## code\n```python\n{item['code'].rstrip()}\n```\n",
        contract={"applies_when": item["description"]},
        provenance={"drafted_by": "agent", "arsenal_id": id, "sources": item["provenance"],
                    "trust": "untrusted" if item["taint"] == Taint.UNTRUSTED.value else "trusted"},
        status="candidate")
    ctx.conn.execute("UPDATE arsenal SET skill_id=? WHERE id=?", (sid, id))
    ctx.conn.commit()
    return sid
