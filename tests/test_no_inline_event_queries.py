from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER = "src/agent/kernel/events.py"
SQL = re.compile(r"\b(FROM|INTO|UPDATE|JOIN)\s+events\b", re.IGNORECASE)
TRIGGER = re.compile(r"CREATE TRIGGER IF NOT EXISTS \w+ .*?\nEND;", re.S)  # part of the table's definition, not a query of the code


def _queries(text: str) -> bool:
    return SQL.search(TRIGGER.sub("", text)) is not None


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
        if _queries(text)
    })
    assert not found, (
        "read events through EventLog.first/last/has/count/events, or EventLog.select for any "
        "other shape; only kernel/events.py writes SQL against the events table: " + ", ".join(found))


def test_the_guard_sees_a_query_split_across_lines():
    src = 'conn.execute("SELECT 1 FROM "\n             "events WHERE task_id=?", (t,))\nf"select x from events where id={i}"'
    assert sorted({line for line, text in _strings(ast.parse(src)) if SQL.search(text)}) == [1, 3]


def test_the_guard_leaves_out_a_trigger_and_nothing_beside_it():
    trigger = "CREATE TRIGGER IF NOT EXISTS t BEFORE INSERT ON events\nWHEN EXISTS (SELECT 1 FROM events)\nBEGIN\n    SELECT 1;\nEND;\n"
    assert not _queries(trigger)
    assert _queries(trigger + "SELECT x FROM events;") and _queries("DELETE FROM events;\n" + trigger)
