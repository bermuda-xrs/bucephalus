from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER = "src/agent/kernel/events.py"
SQL = re.compile(r"\b(FROM|INTO|UPDATE|JOIN)\s+events\b", re.IGNORECASE)


def _strings(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            yield node.lineno, "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_only_the_event_log_names_the_events_table():
    found = sorted({
        f"{p.relative_to(ROOT).as_posix()}:{line}"
        for p in sorted((ROOT / "src" / "agent").rglob("*.py"))
        if p.relative_to(ROOT).as_posix() != OWNER
        for line, text in _strings(ast.parse(p.read_text(encoding="utf-8")))
        if SQL.search(text)
    })
    assert not found, (
        "read events through EventLog.first/last/has/count/events, or EventLog.select for any "
        "other shape; only kernel/events.py writes SQL against the events table: " + ", ".join(found))


def test_the_guard_sees_a_query_split_across_lines():
    src = 'conn.execute("SELECT 1 FROM "\n             "events WHERE task_id=?", (t,))\nf"select x from events where id={i}"'
    assert sorted({line for line, text in _strings(ast.parse(src)) if SQL.search(text)}) == [1, 3]
