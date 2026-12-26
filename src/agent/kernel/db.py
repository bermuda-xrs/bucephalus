from __future__ import annotations

import re
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from pathlib import Path

_CHAIN_LOCK = threading.RLock()


def chain_lock(conn: sqlite3.Connection | None = None) -> threading.RLock:
    return _CHAIN_LOCK

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,
    parent_id       TEXT REFERENCES tasks(id),
    contract_json   TEXT NOT NULL,
    status          TEXT NOT NULL,
    budget_json     TEXT NOT NULL,
    origin          TEXT NOT NULL DEFAULT 'local',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    followup_root   TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    seq         INTEGER NOT NULL,
    type        TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    UNIQUE(task_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(task_id, type);

-- Records are only added. This counts every change, removal or replacement of one, by any program, so that the console
-- reads all of them again at its next check instead of only the new ones. The count only goes up.
CREATE TABLE IF NOT EXISTS event_edits (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    n  INTEGER NOT NULL
);
INSERT OR IGNORE INTO event_edits(id, n) VALUES (1, 0);
CREATE TRIGGER IF NOT EXISTS trg_event_edited AFTER UPDATE ON events
BEGIN
    UPDATE event_edits SET n = n + 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_event_removed AFTER DELETE ON events
BEGIN
    UPDATE event_edits SET n = n + 1;
END;
-- REPLACE takes the old row away without the trigger for a removal
CREATE TRIGGER IF NOT EXISTS trg_event_replaced BEFORE INSERT ON events
WHEN EXISTS (SELECT 1 FROM events WHERE (task_id = NEW.task_id AND seq = NEW.seq) OR id = NEW.id)
BEGIN
    UPDATE event_edits SET n = n + 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_event_edits_up BEFORE UPDATE ON event_edits WHEN NEW.n <= OLD.n OR NEW.id <> OLD.id
BEGIN
    SELECT RAISE(ABORT, 'the count of changed records only goes up');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_edits_kept BEFORE DELETE ON event_edits
BEGIN
    SELECT RAISE(ABORT, 'the count of changed records is kept');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_edits_once BEFORE INSERT ON event_edits WHEN EXISTS (SELECT 1 FROM event_edits)
BEGIN
    SELECT RAISE(IGNORE);
END;

CREATE TABLE IF NOT EXISTS artifacts (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL REFERENCES tasks(id),
    kind         TEXT NOT NULL,
    content      TEXT NOT NULL,
    taint        TEXT NOT NULL,
    origin_json  TEXT NOT NULL,
    n_tokens     INTEGER NOT NULL,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id);

CREATE TABLE IF NOT EXISTS receipts (
    idempotency_key TEXT PRIMARY KEY,
    tool_name       TEXT NOT NULL,
    args_hash       TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    taint       TEXT NOT NULL,
    source_hash TEXT,
    created_at  REAL NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS skills (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    version       INTEGER NOT NULL,
    body          TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    REAL NOT NULL,
    trial_set_json TEXT,
    UNIQUE(name, version)
);

CREATE TABLE IF NOT EXISTS skill_trials (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id    TEXT NOT NULL REFERENCES skills(id),
    task_key    TEXT NOT NULL,
    arm         TEXT NOT NULL,
    success     INTEGER NOT NULL,
    score       REAL,
    paid_tokens INTEGER NOT NULL,
    free_tokens INTEGER NOT NULL,
    wall_ms     INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trials_skill ON skill_trials(skill_id, task_key);

CREATE TABLE IF NOT EXISTS skill_invocations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id   TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    success    INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invocations_skill ON skill_invocations(skill_id);

CREATE TABLE IF NOT EXISTS arsenal (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    code            TEXT NOT NULL,
    test            TEXT NOT NULL,
    signature       TEXT NOT NULL,
    description     TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    taint           TEXT NOT NULL,
    cleared         INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,
    skill_id        TEXT,
    uses            INTEGER NOT NULL DEFAULT 0,
    successes       INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    last_used_at    REAL
);

CREATE TABLE IF NOT EXISTS calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    backend         TEXT NOT NULL,
    model           TEXT,
    purpose         TEXT NOT NULL,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    cost_usd        REAL,
    wall_ms         INTEGER,
    escalated       INTEGER NOT NULL DEFAULT 0,
    thinking        TEXT NOT NULL DEFAULT 'unknown',
    created_at      REAL NOT NULL,
    est_input_tokens INTEGER,
    outcome         TEXT,
    billing         TEXT NOT NULL DEFAULT 'api',
    price_flag      TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_task ON calls(task_id);

CREATE TABLE IF NOT EXISTS monitor_flags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    severity    TEXT NOT NULL,
    finding     TEXT NOT NULL,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    step_id     TEXT,
    tool        TEXT NOT NULL,
    args_json   TEXT NOT NULL,
    preview     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL,
    decided_at  REAL,
    created_at  REAL NOT NULL,
    consumed_at REAL,
    asker       TEXT NOT NULL DEFAULT 'model',
    decided_by  TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);

CREATE TABLE IF NOT EXISTS review_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    step_id     TEXT,
    tool        TEXT NOT NULL,
    arg_taint   TEXT NOT NULL,
    verdict     TEXT NOT NULL,
    rationale   TEXT NOT NULL,
    policy_rule TEXT,
    backend     TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_task ON review_decisions(task_id);

CREATE TABLE IF NOT EXISTS plans (
    id            TEXT NOT NULL,
    task_id       TEXT NOT NULL REFERENCES tasks(id),
    body_json     TEXT NOT NULL,
    status        TEXT NOT NULL,
    approved_hash TEXT,
    created_at    REAL NOT NULL,
    PRIMARY KEY (id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_plans_task ON plans(task_id);


CREATE TABLE IF NOT EXISTS suites (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    owner       TEXT NOT NULL DEFAULT 'local',
    description TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    UNIQUE(owner, name)
);

CREATE TABLE IF NOT EXISTS suite_tasks (
    id             TEXT PRIMARY KEY,
    suite_id       TEXT NOT NULL REFERENCES suites(id) ON DELETE CASCADE,
    task_key       TEXT NOT NULL,
    goal           TEXT NOT NULL,
    success_criterion TEXT NOT NULL DEFAULT 'expected_value',
    output_schema_json TEXT NOT NULL DEFAULT '{}',
    artifact_scope_json TEXT NOT NULL DEFAULT '["work"]',
    fixtures_json  TEXT NOT NULL DEFAULT '{}',
    budget_usd     REAL,
    budget_seconds INTEGER,
    catastrophic   INTEGER NOT NULL DEFAULT 0,
    position       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    UNIQUE(suite_id, task_key)
);
CREATE INDEX IF NOT EXISTS idx_suite_tasks ON suite_tasks(suite_id, position);

CREATE TABLE IF NOT EXISTS documents (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    name       TEXT NOT NULL,
    owner      TEXT NOT NULL DEFAULT 'local',
    body       TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(owner, kind, name)
);
CREATE INDEX IF NOT EXISTS idx_documents_kind ON documents(kind, active);

CREATE TABLE IF NOT EXISTS document_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    owner       TEXT NOT NULL DEFAULT 'local',
    body        TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'local',
    replaced_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dochist ON document_history(kind, name, replaced_at);

CREATE TABLE IF NOT EXISTS deviations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    step_id    TEXT NOT NULL,
    drift      REAL NOT NULL,
    action     TEXT NOT NULL,
    discovery  TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    body,
    source     UNINDEXED,
    ref        UNINDEXED,
    task_id    UNINDEXED,
    kind       UNINDEXED,
    created_at UNINDEXED,
    taint      UNINDEXED,
    layer      UNINDEXED,
    tokenize = 'porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_search_skill_ai AFTER INSERT ON skills
WHEN new.status = 'promoted'
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
    VALUES (new.name || ' - ' || coalesce(json_extract(new.contract_json, '$.applies_when'), '')
                || char(10) || new.body,
            'skill', new.id, '', 'skill', new.created_at,
            CASE json_extract(new.provenance_json, '$.trust')
                 WHEN 'untrusted' THEN 'untrusted' ELSE 'trusted' END, 'skill');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_skill_au AFTER UPDATE OF status ON skills
BEGIN
    DELETE FROM search_index WHERE layer = 'skill' AND ref = old.id;
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
    SELECT new.name || ' - ' || coalesce(json_extract(new.contract_json, '$.applies_when'), '')
               || char(10) || new.body,
           'skill', new.id, '', 'skill', new.created_at,
           CASE json_extract(new.provenance_json, '$.trust')
                WHEN 'untrusted' THEN 'untrusted' ELSE 'trusted' END, 'skill'
    WHERE new.status = 'promoted';
END;

CREATE TRIGGER IF NOT EXISTS trg_search_task_ai_v2 AFTER INSERT ON tasks
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer)
    VALUES (coalesce(json_extract(new.contract_json, '$.goal'), '') || ' ' ||
            coalesce(json_extract(new.contract_json, '$.success_criterion'), ''),
            'contract', new.id, new.id, 'contract', new.created_at, 'history');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_artifact_ai AFTER INSERT ON artifacts
WHEN new.kind IN ('answer', 'plan', 'doc', 'skill_draft')
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer)
    VALUES (new.content, 'artifact', new.id, new.task_id, new.kind,
            new.created_at, 'history');
END;

-- ponytail: tool output is indexed in full for recall, doubling its bytes; a contentless table if size bites
CREATE TRIGGER IF NOT EXISTS trg_search_ledger_ai AFTER INSERT ON artifacts
WHEN new.kind IN ('tool_output', 'ledger_entry')
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
    VALUES (new.content, 'ledger', new.id, new.task_id, new.kind, new.created_at, new.taint, 'ledger');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_action_ai AFTER INSERT ON events
WHEN new.type = 'tool.intent'
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, layer)
    VALUES (substr(coalesce(json_extract(new.payload_json, '$.tool'), '') || ' ' ||
                   coalesce(json_extract(new.payload_json, '$.preview'), ''), 1, 400),
            'action', new.task_id || ':action', new.task_id, 'action', new.created_at, 'history');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_arsenal_ai AFTER INSERT ON arsenal
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
    VALUES (new.signature || char(10) || new.description,
            coalesce(json_extract(new.provenance_json, '$[0].url'), 'task ' || new.task_id),
            new.id, '', 'arsenal', new.created_at, new.taint, 'arsenal');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_arsenal_au AFTER UPDATE OF signature, description, provenance_json, taint
ON arsenal
BEGIN
    DELETE FROM search_index WHERE layer = 'arsenal' AND ref = old.id;
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at, taint, layer)
    VALUES (new.signature || char(10) || new.description,
            coalesce(json_extract(new.provenance_json, '$[0].url'), 'task ' || new.task_id),
            new.id, '', 'arsenal', new.created_at, new.taint, 'arsenal');
END;

CREATE TRIGGER IF NOT EXISTS trg_search_arsenal_ad AFTER DELETE ON arsenal
BEGIN
    DELETE FROM search_index WHERE layer = 'arsenal' AND ref = old.id;
END;

CREATE TABLE IF NOT EXISTS channel_drops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel     TEXT NOT NULL,
    sender      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    body_len    INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drops_created ON channel_drops(created_at);

CREATE TABLE IF NOT EXISTS channel_allowlist (
    channel     TEXT NOT NULL,
    sender      TEXT NOT NULL,
    added_at    REAL NOT NULL,
    added_by    TEXT NOT NULL,
    PRIMARY KEY (channel, sender)
);

CREATE TABLE IF NOT EXISTS webhooks (
    name        TEXT PRIMARY KEY,
    goal        TEXT NOT NULL,
    scope       TEXT NOT NULL,
    secret_hash TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    last_fired  REAL,
    kind        TEXT NOT NULL DEFAULT 'plain'
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    hook        TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    task_id     TEXT,
    created_at  REAL NOT NULL,
    PRIMARY KEY (hook, delivery_id)
);

CREATE TABLE IF NOT EXISTS github_kept (
    event_key    TEXT PRIMARY KEY,
    repo         TEXT NOT NULL,
    actor        TEXT NOT NULL,
    event        TEXT NOT NULL,
    delivery_id  TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    happened_at  REAL,
    tries        INTEGER NOT NULL DEFAULT 0,
    next_at      REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS channel_routes (
    task_id     TEXT PRIMARY KEY REFERENCES tasks(id),
    channel     TEXT NOT NULL,
    chat_id     TEXT NOT NULL,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_updates (
    channel     TEXT NOT NULL,
    update_id   INTEGER NOT NULL,
    seen_at     REAL NOT NULL,
    PRIMARY KEY (channel, update_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(id),
    parent_id       TEXT REFERENCES sessions(id),
    status          TEXT NOT NULL,
    opened_reason   TEXT NOT NULL,
    seed_artifact   TEXT,
    memory_json     TEXT NOT NULL,
    created_at      REAL NOT NULL,
    closed_at       REAL
);
CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(task_id);

CREATE TABLE IF NOT EXISTS task_tombstones (
    task_id     TEXT PRIMARY KEY,
    removed_at  REAL NOT NULL,
    head        TEXT NOT NULL,
    events      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS presets (
    name        TEXT PRIMARY KEY,
    body_json   TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    pinned      INTEGER NOT NULL DEFAULT 0,
    branch_after TEXT
);
CREATE TABLE IF NOT EXISTS conversation_tasks (
    task_id         TEXT PRIMARY KEY REFERENCES tasks(id),
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    position        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversation_tasks
    ON conversation_tasks(conversation_id, position);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_one_open
    ON sessions(task_id) WHERE status = 'open';
CREATE TRIGGER IF NOT EXISTS sessions_same_attempt
BEFORE INSERT ON sessions
WHEN NEW.parent_id IS NOT NULL
 AND (SELECT task_id FROM sessions WHERE id = NEW.parent_id) IS NOT NEW.task_id
BEGIN
    SELECT RAISE(ABORT, 'a session may only descend from a session of the same task');
END;

CREATE TABLE IF NOT EXISTS schedules (
    id            TEXT PRIMARY KEY,
    spec          TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    budget_json   TEXT NOT NULL,
    created_at    REAL NOT NULL,
    removed_at    REAL,
    paused_at     REAL
);
CREATE TABLE IF NOT EXISTS schedule_firings (
    schedule_id   TEXT NOT NULL REFERENCES schedules(id),
    occurrence    INTEGER NOT NULL,     -- the slot's epoch, not when it ran
    outcome       TEXT NOT NULL,
    task_id       TEXT REFERENCES tasks(id),
    detail_json   TEXT NOT NULL,
    recorded_at   REAL NOT NULL,
    PRIMARY KEY (schedule_id, occurrence)
);
CREATE TABLE IF NOT EXISTS notifications (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES tasks(id),
    kind          TEXT NOT NULL,
    detail_json   TEXT NOT NULL,
    created_at    REAL NOT NULL,
    seen_at       REAL
);
"""


BUSY_WAIT_S = 30.0
CLOSED = "Cannot operate on a closed database."


def _wait_out(work, codes: tuple[int, ...]):
    # SQLite answers these at once, without its own busy timeout
    deadline = time.monotonic() + BUSY_WAIT_S
    while True:
        try:
            return work()
        except sqlite3.OperationalError as e:
            if e.sqlite_errorcode not in codes or time.monotonic() >= deadline:
                raise
        time.sleep(0.01)


class _Use:
    # Python's sqlite3 ends the whole program when a connection is closed while another thread is inside a call on it.
    # Every call that lets other threads run goes through here, and closing waits until nobody is inside.
    def __init__(self):
        self.state, self.inside, self.closed = threading.Condition(), 0, False

    def __enter__(self):
        with self.state:
            if self.closed:
                raise sqlite3.ProgrammingError(CLOSED)
            self.inside += 1

    def __exit__(self, *exc):
        with self.state:
            self.inside -= 1
            if self.closed and not self.inside:
                self.state.notify_all()

    def finish(self, wait_s: float) -> bool:
        with self.state:
            self.closed = True
            return self.state.wait_for(lambda: not self.inside, wait_s)


class _Cursor(sqlite3.Cursor):
    def execute(self, *args):
        with self.connection.use:
            return super().execute(*args)

    def executemany(self, *args):
        with self.connection.use:
            return super().executemany(*args)

    def fetchone(self):
        with self.connection.use:
            return super().fetchone()

    def fetchmany(self, *args, **kw):
        with self.connection.use:
            return super().fetchmany(*args, **kw)

    def fetchall(self):
        with self.connection.use:
            return super().fetchall()

    def __next__(self):
        with self.connection.use:
            return super().__next__()


class _Connection(sqlite3.Connection):
    def __init__(self, *args, **kw):
        self.use = _Use()
        super().__init__(*args, **kw)

    @property
    def in_use(self) -> bool:
        return self.use.inside > 0

    def cursor(self, factory=_Cursor):
        return super().cursor(factory)

    def execute(self, *args):
        run = self.cursor().execute  # the execute of sqlite3.Connection makes a plain cursor, which nobody waits for
        if self.in_transaction:
            return run(*args)
        # another thread's open read on this connection holds an old view of the file, and a write waits for it to end
        return _wait_out(lambda: run(*args), (sqlite3.SQLITE_BUSY_SNAPSHOT,))

    def executemany(self, *args):
        return self.cursor().executemany(*args)

    def commit(self) -> None:
        with self.use:
            super().commit()

    def rollback(self) -> None:
        with self.use:
            super().rollback()

    def backup(self, *args, **kw) -> None:
        with self.use:
            super().backup(*args, **kw)

    def close(self) -> None:
        if not self.use.finish(BUSY_WAIT_S):
            self.interrupt()
            if not self.use.finish(5):
                return  # still inside: Python closes it when the last thread lets go
        super().close()


class _Shared(_Connection):
    # A read that one thread has open holds an old view of the file for its whole connection, so with one connection for all
    # threads a thread does not see what it just saved. Each thread gets its own; the thread that opened this one uses it.
    def __init__(self, path, *args, **kw):
        self._path, self._watch = Path(path).absolute(), None
        self._local, self._others, self._lock, self._closed = threading.local(), weakref.WeakSet(), threading.Lock(), False
        self._local.first = True
        super().__init__(path, *args, **kw)

    def _mine(self) -> _Connection | None:
        if getattr(self._local, "first", False):
            return None
        mine = getattr(self._local, "conn", None)
        if mine is None:
            with self._lock:
                if self._closed:
                    raise sqlite3.ProgrammingError(CLOSED)
                mine = self._local.conn = connect(self._path)
                self._others.add(mine)
        return mine

    def cursor(self, factory=_Cursor):
        mine = self._mine()
        return mine.cursor(factory) if mine else super().cursor(factory)

    def execute(self, *args):
        mine = self._mine()
        return mine.execute(*args) if mine else super().execute(*args)

    def commit(self) -> None:
        mine = self._mine()
        return mine.commit() if mine else super().commit()

    def rollback(self) -> None:
        mine = self._mine()
        return mine.rollback() if mine else super().rollback()

    def backup(self, *args, **kw) -> None:
        mine = self._mine()
        return mine.backup(*args, **kw) if mine else super().backup(*args, **kw)

    @property
    def in_transaction(self) -> bool:
        return sqlite3.Connection.in_transaction.__get__(self._mine() or self)

    @property
    def in_use(self) -> bool:
        with self._lock:
            return self.use.inside > 0 or any(c.in_use for c in self._others)

    def version(self) -> tuple:
        # data_version tells a connection about the commits of all others, so this one never writes and never keeps a read open
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError(CLOSED)
            if self._watch is None:
                self._watch = connect(self._path)
                self._others.add(self._watch)
            return tuple(self._watch.execute(f"PRAGMA {name}").fetchone()[0] for name in ("schema_version", "data_version"))

    def close(self) -> None:
        with self._lock:
            self._closed = True
            others = list(self._others)
        for c in others:
            c.close()
        super().close()


def connect(db_path: str | Path, factory=_Connection) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path), timeout=BUSY_WAIT_S, isolation_level=None, check_same_thread=False,
        cached_statements=0, factory=factory,
    )
    _wait_out(lambda: conn.execute("PRAGMA journal_mode = WAL"), (sqlite3.SQLITE_BUSY,))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA secure_delete = FAST")  # else moving rows leaves old copies that a later delete cannot reach
    return conn


_ADDED_COLUMNS = (
    ("tasks", "origin", "TEXT NOT NULL DEFAULT 'local'"),
    ("tasks", "followup_root", "TEXT"),
    ("approvals", "consumed_at", "REAL"),
    ("approvals", "asker", "TEXT NOT NULL DEFAULT 'model'"),
    ("approvals", "decided_by", "TEXT"),
    ("calls", "model", "TEXT"),
    ("calls", "est_input_tokens", "INTEGER"),
    ("calls", "billing", "TEXT NOT NULL DEFAULT 'api'"),
    ("calls", "price_flag", "TEXT"),
    ("conversations", "pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("conversations", "branch_after", "TEXT"),
    ("schedules", "paused_at", "REAL"),
    ("skills", "trial_set_json", "TEXT"),
    ("webhooks", "kind", "TEXT NOT NULL DEFAULT 'plain'"),
)


_SCHEMA_NAMES = frozenset(re.findall(r"^CREATE (?:VIRTUAL |UNIQUE )?(?:TABLE|INDEX|TRIGGER) IF NOT EXISTS (\w+)", SCHEMA_SQL, re.M)
                          + ["idx_calls_returned"])
_RETIRED_NAMES = frozenset({"trg_search_task_ai", "idx_calls_route"})
SEARCH_FILLED = 1  # PRAGMA user_version: every task is in the search index, and memory rows have negative rowids


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, tuple]:
    return {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}


def _up_to_date(conn: sqlite3.Connection) -> bool:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    return (_SCHEMA_NAMES <= names and not _RETIRED_NAMES & names
            and conn.execute("PRAGMA user_version").fetchone()[0] >= SEARCH_FILLED
            and all(column in _columns(conn, table) for table, column, _ in _ADDED_COLUMNS)
            and "layer" in _columns(conn, "search_index")
            and not _columns(conn, "calls")["input_tokens"][3]
            and bool(_columns(conn, "plans")["task_id"][5]))


def _run_schema(conn: sqlite3.Connection) -> None:
    # not executescript: it commits the transaction the upgrade runs in
    statement = ""
    for line in SCHEMA_SQL.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


def _add_missing_columns(conn: sqlite3.Connection) -> list[str]:
    added = []
    for table, column, decl in _ADDED_COLUMNS:
        cols = _columns(conn, table)
        if not cols:
            continue
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            added.append(f"{table}.{column}")
    return added


def _calls_allow_unreturned(conn: sqlite3.Connection) -> bool:
    info = {r[1]: r[3] for r in conn.execute("PRAGMA table_info(calls)")}
    if not info or info.get("input_tokens") == 0:
        return False
    ddl = re.search(r"CREATE TABLE IF NOT EXISTS calls \(.*?\n\);", SCHEMA_SQL, re.S).group(0)
    cols = ("id, task_id, backend, purpose, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens, cost_usd, wall_ms, "
            "escalated, thinking, created_at")
    conn.execute("ALTER TABLE calls RENAME TO calls_pre_d36")
    conn.execute(ddl)
    conn.execute(f"INSERT INTO calls({cols}, outcome) "
                 f"SELECT {cols}, 'returned' FROM calls_pre_d36")
    conn.execute("DROP TABLE calls_pre_d36")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_task ON calls(task_id)")
    return True


def _plans_keyed_by_task(conn: sqlite3.Connection) -> bool:
    info = {r[1]: r[5] for r in conn.execute("PRAGMA table_info(plans)")}
    if not info or info.get("task_id"):
        return False
    ddl = re.search(r"CREATE TABLE IF NOT EXISTS plans \(.*?\n\);",
                    SCHEMA_SQL, re.S).group(0)
    cols = "id, task_id, body_json, status, approved_hash, created_at"
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute("ALTER TABLE plans RENAME TO plans_pre_d24")
        conn.execute(ddl)
        conn.execute(f"INSERT INTO plans({cols}) SELECT {cols} FROM plans_pre_d24")
        conn.execute("DROP TABLE plans_pre_d24")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_plans_task ON plans(task_id)")
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")
    return True


def _search_index_has_layer(conn: sqlite3.Connection) -> bool:
    if "layer" in _columns(conn, "search_index"):
        return False
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_search_%'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE search_index")
    _run_schema(conn)
    return True


def _fill_search_index(conn: sqlite3.Connection, redo: bool) -> None:
    from .search import MEMORY_ROWS, refill, verify

    conn.execute("SAVEPOINT fill")
    try:
        if redo or not verify(conn)["consistent"]:
            refill(conn)
    except sqlite3.OperationalError:
        if redo:
            raise
        conn.execute("ROLLBACK TO fill")  # one unreadable row must not keep the database shut; `search` reports it
    conn.execute("RELEASE fill")
    conn.execute(f"DELETE FROM search_index WHERE layer = 'memory' AND NOT {MEMORY_ROWS}")
    conn.execute(f"PRAGMA user_version = {SEARCH_FILLED}")


@contextmanager
def immediately(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def transaction(conn: sqlite3.Connection):
    # the chain lock comes first, here and in EventLog.append: taken in the other order, two threads wait for each other
    with _CHAIN_LOCK:
        if conn.in_transaction:
            yield conn
            return
        w = connect(conn.execute("PRAGMA database_list").fetchone()[2])
        try:
            with immediately(w):
                yield w
        finally:
            w.close()


def init_schema(conn: sqlite3.Connection) -> None:
    if _up_to_date(conn):
        return
    with immediately(conn):
        if not _up_to_date(conn):  # another program may have done it while this one waited
            _upgrade(conn)


def _upgrade(conn: sqlite3.Connection) -> None:
    _run_schema(conn)
    if "approvals.asker" in _add_missing_columns(conn):
        conn.execute("UPDATE approvals SET asker='harness' WHERE consumed_at IS NULL AND (tool='plan_limit' OR "
                     "(tool='pr_push' AND task_id IN (SELECT id FROM tasks WHERE status='done')))")
    redo = _search_index_has_layer(conn)  # first: a trigger that names a missing column stops every table rename
    _calls_allow_unreturned(conn)
    conn.execute("DROP INDEX IF EXISTS idx_calls_route")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_returned ON calls(backend, purpose, output_tokens) WHERE outcome='returned'")
    _plans_keyed_by_task(conn)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_search_task_ai'").fetchone():
        conn.execute("DROP TRIGGER trg_search_task_ai")
        redo = True
    _fill_search_index(conn, redo)


def open_db(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path, _Shared)
    init_schema(conn)
    return conn


def snapshot(conn: sqlite3.Connection, dest: str | Path) -> Path:
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"{dest} exists; refusing to overwrite evidence")
    dest.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(str(dest))
    try:
        conn.backup(out)
    finally:
        out.close()
    return dest
