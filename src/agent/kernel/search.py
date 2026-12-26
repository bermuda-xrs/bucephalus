from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass

from .db import immediately, transaction
from .events import EventLog
from .types import Taint

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
SNIPPET_TOKENS = 24
MAX_BODY_CHARS = 400

INDEXED_ARTIFACT_KINDS = ("answer", "plan", "doc", "skill_draft")
LEDGER_KINDS = ("tool_output", "ledger_entry")

# ponytail: one task's actions take one result, picked from the best ACTION_SCAN matches; past that a page can
# come up short. Raise it, or dedupe in SQL, if histories outgrow it.
ACTION_SCAN = 500

CONTRACT_INDEX_BODY = (
    "coalesce(json_extract(contract_json, '$.goal'), '') || ' ' || "
    "coalesce(json_extract(contract_json, '$.success_criterion'), '')")

LAYERS = ("ledger", "history", "arsenal", "skill", "memory")

SKILL_INDEX_BODY = (
    "name || ' - ' || coalesce(json_extract(contract_json, '$.applies_when'), '') "
    "|| char(10) || body")
SKILL_INDEX_TAINT = (
    "CASE json_extract(provenance_json, '$.trust') "
    "WHEN 'untrusted' THEN 'untrusted' ELSE 'trusted' END")

_WORD = re.compile(r"\w{3,}")
_SHORT = re.compile(r"\b\w{1,2}\b")
_STOP = frozenset(
    "the and for with that this from into your you are was were will not but "
    "have has had can should would when what which who how why all any use "
    "using used make makes made".split()
)


class SearchUnavailable(RuntimeError):
    ...


@dataclass(frozen=True)
class Found:
    id: str
    layer: str
    kind: str
    source: str
    task_id: str
    created_at: float
    snippet: str
    taint: Taint


def _unavailable(e: sqlite3.OperationalError) -> SearchUnavailable | None:
    if "no such table" in str(e):
        return SearchUnavailable("search_index is missing; this SQLite build may lack FTS5")
    return None


def any_of(text: str) -> str:
    terms = {w.lower() for w in _WORD.findall(text or "")} - _STOP
    return " OR ".join(f'"{t}"' for t in sorted(terms))


def left_out(text: str) -> str:
    words = [w.lower() for w in _WORD.findall(text or "")]
    parts = (("too short", _SHORT.findall((text or "").lower())), ("too common", [w for w in words if w in _STOP]))
    return "; ".join(f"{why} to search for: {', '.join(dict.fromkeys(ws))}" for why, ws in parts if ws)


# ponytail: BM25 over FTS5 only; add embeddings when a measured miss rate on real queries justifies them.
def find(conn: sqlite3.Connection, query: str, layers=None, limit: int = DEFAULT_LIMIT, offset: int = 0,
         tasks: set[str] | None = None) -> list[Found]:
    layers = tuple(layers or LAYERS)
    if set(layers) - set(LAYERS):
        raise ValueError(f"unknown layers {sorted(set(layers) - set(LAYERS))}; expected {LAYERS}")
    limit, offset = max(1, min(int(limit), MAX_LIMIT)), max(0, int(offset))
    match = any_of(query)
    if not match or (tasks is not None and not tasks):
        return []
    scope, args = "", []
    if tasks is not None:
        scope = f" AND task_id IN ({','.join('?' * len(tasks))})"
        args = sorted(tasks)
    try:
        # the index cannot look for one layer: it finds the words in the whole history and only then drops the rest
        if set(layers) == {"skill"} and not conn.execute("SELECT 1 FROM skills WHERE status = 'promoted' LIMIT 1").fetchone():
            return []
        rows = conn.execute(
            f"""SELECT ref, layer, kind, source, task_id, created_at, taint,
                       snippet(search_index, 0, '', '', ' … ', {SNIPPET_TOKENS})
                FROM search_index
                WHERE search_index MATCH ? AND layer IN ({",".join("?" * len(layers))}){scope}
                ORDER BY rank LIMIT ?""",
            (match, *layers, *args, ACTION_SCAN)).fetchall()
    except sqlite3.OperationalError as e:
        raise (_unavailable(e) or e) from e
    seen, out = set(), []
    for ref, layer, kind, source, task_id, created_at, taint, snip in rows:
        if (layer, ref) not in seen:
            seen.add((layer, ref))
            out.append(Found(ref, layer, kind, source, task_id, created_at, (snip or "")[:MAX_BODY_CHARS],
                             Taint(taint or Taint.UNTRUSTED)))
    return out[offset:offset + limit]


MEMORY_ROWS = "rowid < 0"  # the index has no other way to reach one layer without reading every row


def sync_memory(conn: sqlite3.Connection, store) -> None:
    from ..memory.store import INTACT, check_fingerprint, parse_entries

    def wanted() -> list[tuple]:
        texts = store.texts()
        accepted = check_fingerprint(store, texts) == INTACT
        rows = [(e.text, fname, f"{tier}:{i}", (e.taint if accepted else Taint.UNTRUSTED).value)
                for tier, (fname, _) in store.FILES.items() for i, e in enumerate(parse_entries(texts[tier]))]
        return [(-n, *row) for n, row in enumerate(rows, 1)]

    if wanted() == conn.execute(
            f"SELECT rowid, body, source, ref, taint FROM search_index WHERE {MEMORY_ROWS} ORDER BY rowid DESC").fetchall():
        return
    with transaction(conn) as w:  # the files are read inside it, so the last sync to commit saw the newest text
        w.execute(f"DELETE FROM search_index WHERE {MEMORY_ROWS}")
        w.executemany(
            """INSERT INTO search_index(rowid, body, source, ref, taint, created_at, task_id, kind, layer)
               VALUES (?,?,?,?,?,?,'','memory','memory')""",
            [(*row, time.time()) for row in wanted()])


def _session_of(conn: sqlite3.Connection, task_id: str) -> str:
    from .scope import run_root
    from .sessions import root_session

    root = run_root(conn, task_id)
    return root_session(conn, root) or root


def rebuild(conn: sqlite3.Connection) -> int:
    with immediately(conn):
        refill(conn)
    return conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0]


def refill(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM search_index WHERE layer IS NOT 'memory'")
    conn.execute(
        f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer)
           SELECT {CONTRACT_INDEX_BODY}, 'contract', id, id, 'contract',
                  created_at, 'history'
           FROM tasks ORDER BY created_at, rowid"""
    )
    placeholders = ",".join("?" * len(INDEXED_ARTIFACT_KINDS))
    conn.execute(
        f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer)
            SELECT content, 'artifact', id, task_id, kind, created_at, 'history'
            FROM artifacts WHERE kind IN ({placeholders})
            ORDER BY created_at, rowid""",
        INDEXED_ARTIFACT_KINDS,
    )
    conn.execute(
        f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
            SELECT content, 'ledger', id, task_id, kind, created_at, taint, 'ledger'
            FROM artifacts WHERE kind IN ({",".join("?" * len(LEDGER_KINDS))})
            ORDER BY created_at, rowid""",
        LEDGER_KINDS,
    )
    conn.executemany(
        "INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer) "
        "VALUES (?, 'action', ?, ?, 'action', ?, 'history')",
        [(body, f"{tid}:action", tid, at) for body, tid, at in EventLog(conn).select(
            "substr(coalesce(json_extract(payload_json, '$.tool'), '') || ' ' || "
            "coalesce(json_extract(payload_json, '$.preview'), ''), 1, 400), task_id, created_at",
            "WHERE type = 'tool.intent' ORDER BY id")],
    )
    conn.execute(
        f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
            SELECT {SKILL_INDEX_BODY}, 'skill', id, '', 'skill', created_at, {SKILL_INDEX_TAINT}, 'skill'
            FROM skills WHERE status = 'promoted' ORDER BY created_at, rowid"""
    )
    conn.execute(
        """INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
           SELECT signature || char(10) || description,
                  coalesce(json_extract(provenance_json, '$[0].url'), 'task ' || task_id),
                  id, '', 'arsenal', created_at, taint, 'arsenal'
           FROM arsenal ORDER BY created_at, rowid"""
    )


def verify(conn: sqlite3.Connection) -> dict:
    indexed = conn.execute(
        "SELECT COUNT(*) FROM search_index WHERE layer IN ('history', 'ledger')").fetchone()[0]
    contracts = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    placeholders = ",".join("?" * len(INDEXED_ARTIFACT_KINDS))
    arts = conn.execute(
        f"SELECT COUNT(*) FROM artifacts WHERE kind IN ({placeholders})",
        INDEXED_ARTIFACT_KINDS,
    ).fetchone()[0]
    actions = EventLog(conn).select("COUNT(*)", "WHERE type = 'tool.intent'")[0][0]
    ledger = conn.execute(
        f"SELECT COUNT(*) FROM artifacts WHERE kind IN ({','.join('?' * len(LEDGER_KINDS))})",
        LEDGER_KINDS).fetchone()[0]
    expected = contracts + arts + actions + ledger
    return {
        "indexed": indexed,
        "expected": expected,
        "contracts": contracts,
        "artifacts": arts,
        "actions": actions,
        "ledger": ledger,
        "consistent": indexed == expected,
        "excluded_tool_outputs": conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE kind = 'tool_output'"
        ).fetchone()[0],
    }


def summarise_contract(body: str) -> str:
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return body[:MAX_BODY_CHARS]
    goal = str(d.get("goal") or "")
    crit = str(d.get("success_criterion") or "")
    return (f"{goal} [criterion: {crit}]" if crit else goal)[:MAX_BODY_CHARS]
