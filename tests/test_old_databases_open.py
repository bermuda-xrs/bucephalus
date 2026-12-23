import sqlite3
from pathlib import Path

import pytest

from agent.kernel.db import open_db
from agent.kernel.search import find

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("schema", ["schema-2026-09-13.sql", "schema-2026-09-17.sql"])
def test_a_database_from_before_the_search_layers_opens_with_its_rows(tmp_path, schema):
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript((FIXTURES / schema).read_text(encoding="utf-8"))
    c.execute("INSERT INTO tasks(id, contract_json, status, budget_json, created_at, updated_at) "
              "VALUES ('t1', '{\"goal\": \"tidy the bookshelf\"}', 'done', '{}', 1.0, 1.0)")
    c.execute("INSERT INTO calls(task_id, backend, purpose, input_tokens, output_tokens, cost_usd, wall_ms, created_at) "
              "VALUES ('t1', 'cloud', 'step', 10, 5, 0.25, 7, 1.0)")
    c.commit()
    c.close()
    for _ in range(2):
        conn = open_db(db)
        assert conn.execute("SELECT id, status FROM tasks").fetchall() == [("t1", "done")]
        assert conn.execute("SELECT input_tokens, cost_usd FROM calls").fetchall() == [(10, 0.25)]
        assert [f.id for f in find(conn, "bookshelf")] == ["t1"]
        conn.close()
