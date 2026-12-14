from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field

from .types import Taint

DEFAULT_LIMIT = 5
MAX_LIMIT = 20
SNIPPET_TOKENS = 24
MAX_BODY_CHARS = 400

INDEXED_ARTIFACT_KINDS = ("answer", "plan", "doc", "skill_draft")
LEDGER_KINDS = ("tool_output", "ledger_entry")
HISTORY_SOURCES = ("contract", "artifact", "action")

# ponytail: one task's actions take one result, picked from the best ACTION_SCAN matches; past that a page can
# come up short. Raise it, or dedupe in SQL, if histories outgrow it.
ACTION_SCAN = 500

CONTRACT_INDEX_BODY = (
    "coalesce(json_extract(contract_json, '$.goal'), '') || ' ' || "
    "coalesce(json_extract(contract_json, '$.success_criterion'), '')")

KINDS = ("arsenal", "skill", "memory", "doc", "history", "run")
PUT_KINDS = ("arsenal", "memory", "doc", "run")
HISTORY = "source IN ('contract', 'artifact', 'action', 'ledger')"
LAYER = (f"CASE WHEN source = 'artifact' AND kind = 'doc' THEN 'doc' "
         f"WHEN {HISTORY} THEN 'history' ELSE kind END")
SUMMARY_CHARS = 200

SKILL_INDEX_BODY = (
    "name || ' - ' || coalesce(json_extract(contract_json, '$.applies_when'), '') "
    "|| char(10) || body")
SKILL_INDEX_TAINT = (
    "CASE json_extract(provenance_json, '$.trust') "
    "WHEN 'untrusted' THEN 'untrusted' ELSE 'trusted' END")

_WORD = re.compile(r"\w{3,}")
_STOP = frozenset(
    "the and for with that this from into your you are was were will not but "
    "have has had can should would when what which who how why all any use "
    "using used make makes made".split()
)


class SearchUnavailable(RuntimeError):
    ...


@dataclass
class Hit:
    session_id: str
    task_id: str
    source: str
    kind: str
    ref: str
    created_at: float
    snippet: str
    taint: Taint = field(default=Taint.UNTRUSTED)

    def as_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "task_id": self.task_id,
            "source": self.source,
            "kind": self.kind,
            "ref": self.ref,
            "created_at": self.created_at,
            "snippet": self.snippet,
            "taint": self.taint.value,
        }


@dataclass
class Found:
    id: str
    kind: str
    source: str
    summary: str
    taint: Taint


def _unavailable(e: sqlite3.OperationalError) -> SearchUnavailable | None:
    if "no such table" in str(e):
        return SearchUnavailable("search_index is missing; this SQLite build may lack FTS5")
    return None


def any_of(text: str) -> str:
    terms = {w.lower() for w in _WORD.findall(text or "")} - _STOP
    return " OR ".join(f'"{t}"' for t in sorted(terms))


# ponytail: BM25 over FTS5 only; add embeddings when a measured miss rate on real queries justifies them.
def find(conn: sqlite3.Connection, query: str, kinds=None, k: int = DEFAULT_LIMIT) -> list[Found]:
    kinds = tuple(kinds or KINDS)
    if set(kinds) - set(KINDS):
        raise ValueError(f"unknown kinds {sorted(set(kinds) - set(KINDS))}; expected {KINDS}")
    k = max(1, min(int(k), MAX_LIMIT))
    match = any_of(query)
    if not match:
        return []
    try:
        rows = conn.execute(
            f"""SELECT ref, {LAYER}, source, body, taint FROM search_index
                WHERE search_index MATCH ? AND {LAYER} IN ({",".join("?" * len(kinds))})
                ORDER BY rank LIMIT ?""",
            (match, *kinds, ACTION_SCAN)).fetchall()
    except sqlite3.OperationalError as e:
        raise (_unavailable(e) or e) from e
    seen, out = set(), []
    for ref, kind, source, body, taint in rows:
        if (kind, ref) in seen:
            continue
        seen.add((kind, ref))
        out.append(Found(ref, kind, source, (body or "").split("\n", 1)[0][:SUMMARY_CHARS],
                         Taint(taint or Taint.UNTRUSTED)))
    return out[:k]


def get(conn: sqlite3.Connection, id: str) -> str | None:
    row = conn.execute("SELECT body FROM search_index WHERE ref = ? LIMIT 1", (id,)).fetchone()
    return row[0] if row else None


def put(conn: sqlite3.Connection, kind: str, ref: str, body: str, source: str,
        taint: Taint = Taint.UNTRUSTED) -> None:
    if kind not in PUT_KINDS or source in ("contract", "artifact", "action"):
        raise ValueError(f"put takes kinds {PUT_KINDS} with a source other than history's; "
                         f"got {kind!r} from {source!r}")
    conn.execute(f"DELETE FROM search_index WHERE kind = ? AND ref = ? AND NOT {HISTORY}", (kind, ref))
    conn.execute(
        """INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint)
           VALUES (?,?,?,'',?,?,?)""",
        (body, source, ref, kind, time.time(), Taint(taint).value))
    conn.commit()


def sync_memory(conn: sqlite3.Connection, store) -> None:
    conn.execute(f"DELETE FROM search_index WHERE kind = 'memory' AND NOT {HISTORY}")
    for tier, (fname, _) in store.FILES.items():
        for i, e in enumerate(store.entries(tier)):
            put(conn, "memory", f"{tier}:{i}", e.text, fname, e.taint)
    conn.commit()


def _session_of(conn: sqlite3.Connection, task_id: str) -> str:
    from .sessions import root_session

    row = conn.execute(
        """WITH RECURSIVE up(id, parent_id) AS (
               SELECT id, parent_id FROM tasks WHERE id = ?
               UNION ALL
               SELECT t.id, t.parent_id FROM tasks t JOIN up ON t.id = up.parent_id
           )
           SELECT id FROM up WHERE parent_id IS NULL LIMIT 1""",
        (task_id,),
    ).fetchone()
    root = row[0] if row else task_id
    return root_session(conn, root) or root


def search(conn: sqlite3.Connection, query: str, limit: int = DEFAULT_LIMIT,
           offset: int = 0,
           allowed_tasks: set[str] | None = None,
           sources: tuple[str, ...] = HISTORY_SOURCES) -> list[Hit]:
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    if not (query or "").strip():
        return []
    if allowed_tasks is not None and not allowed_tasks:
        return []
    scope_sql = " AND source IN (%s)" % ",".join("?" * len(sources))
    scope_args = list(sources)
    if allowed_tasks is not None:
        scope_sql += " AND task_id IN (%s)" % ",".join("?" * len(allowed_tasks))
        scope_args += sorted(allowed_tasks)
    try:
        rows = conn.execute(
            f"""SELECT snippet(search_index, 0, '', '', ' … ', {SNIPPET_TOKENS}),
                       source, ref, task_id, kind, created_at
                FROM search_index
                WHERE search_index MATCH ? AND {HISTORY}{scope_sql}
                ORDER BY rank
                LIMIT ?""",
            (query, *scope_args, ACTION_SCAN),
        ).fetchall()
    except sqlite3.OperationalError as e:
        if _unavailable(e):
            raise _unavailable(e) from e
        raise ValueError(f"malformed search query {query!r}: {e}") from e

    acted, kept = set(), []
    for row in rows:
        if row[1] == "action":
            if row[3] in acted:
                continue
            acted.add(row[3])
        kept.append(row)
    rows = kept[offset:offset + limit]
    return [
        Hit(session_id=_session_of(conn, task_id), task_id=task_id,
            source=source, kind=kind, ref=ref, created_at=created_at,
            snippet=(snip or "")[:MAX_BODY_CHARS])
        for snip, source, ref, task_id, kind, created_at in rows
    ]


def rebuild(conn: sqlite3.Connection) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(f"DELETE FROM search_index WHERE {HISTORY} OR kind = 'skill'")
        conn.execute(
            f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at)
               SELECT {CONTRACT_INDEX_BODY}, 'contract', id, id, 'contract',
                      created_at
               FROM tasks ORDER BY created_at, rowid"""
        )
        placeholders = ",".join("?" * len(INDEXED_ARTIFACT_KINDS))
        conn.execute(
            f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at)
                SELECT content, 'artifact', id, task_id, kind, created_at
                FROM artifacts WHERE kind IN ({placeholders})
                ORDER BY created_at, rowid""",
            INDEXED_ARTIFACT_KINDS,
        )
        conn.execute(
            f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint)
                SELECT content, 'ledger', id, task_id, kind, created_at, taint
                FROM artifacts WHERE kind IN ({",".join("?" * len(LEDGER_KINDS))})
                ORDER BY created_at, rowid""",
            LEDGER_KINDS,
        )
        conn.execute(
            """INSERT INTO search_index(body, source, ref, task_id, kind, created_at)
               SELECT substr(coalesce(json_extract(payload_json, '$.tool'), '') || ' ' ||
                             coalesce(json_extract(payload_json, '$.preview'), ''), 1, 400),
                      'action', task_id || ':action', task_id, 'action', created_at
               FROM events WHERE type = 'tool.intent' ORDER BY id"""
        )
        conn.execute(
            f"""INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint)
                SELECT {SKILL_INDEX_BODY}, 'skill', id, '', 'skill', created_at, {SKILL_INDEX_TAINT}
                FROM skills WHERE status = 'promoted' ORDER BY created_at, rowid"""
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0]


def verify(conn: sqlite3.Connection) -> dict:
    indexed = conn.execute(
        f"SELECT COUNT(*) FROM search_index WHERE {HISTORY}").fetchone()[0]
    contracts = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    placeholders = ",".join("?" * len(INDEXED_ARTIFACT_KINDS))
    arts = conn.execute(
        f"SELECT COUNT(*) FROM artifacts WHERE kind IN ({placeholders})",
        INDEXED_ARTIFACT_KINDS,
    ).fetchone()[0]
    actions = conn.execute("SELECT COUNT(*) FROM events WHERE type = 'tool.intent'").fetchone()[0]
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
