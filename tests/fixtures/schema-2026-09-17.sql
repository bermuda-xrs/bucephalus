CREATE TABLE tasks (
    id              TEXT PRIMARY KEY,
    parent_id       TEXT REFERENCES tasks(id),
    contract_json   TEXT NOT NULL,
    status          TEXT NOT NULL,     -- pending|running|paused|done|failed|halted
    budget_json     TEXT NOT NULL,
    -- A4. Where this task came from: 'local' or a channel name. DURABLE, and
    -- never updated. Restrictions are derived from it at check time rather
    -- than applied at creation, so a parked channel task that outlives the
    -- process it was created in comes back restricted. See security/origin.py.
    origin          TEXT NOT NULL DEFAULT 'local',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);

CREATE TABLE events (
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

CREATE INDEX idx_events_task ON events(task_id, seq);

CREATE TABLE artifacts (
    id           TEXT PRIMARY KEY,      -- content hash
    task_id      TEXT NOT NULL REFERENCES tasks(id),
    kind         TEXT NOT NULL,         -- tool_output|plan|answer|doc|skill_draft
    content      TEXT NOT NULL,
    taint        TEXT NOT NULL,         -- trusted|user|untrusted
    origin_json  TEXT NOT NULL,
    n_tokens     INTEGER NOT NULL,
    created_at   REAL NOT NULL
);

CREATE INDEX idx_artifacts_task ON artifacts(task_id);

CREATE TABLE receipts (
    idempotency_key TEXT PRIMARY KEY,
    tool_name       TEXT NOT NULL,
    args_hash       TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      REAL NOT NULL
);

CREATE TABLE semantic_cache (
    key         TEXT PRIMARY KEY,       -- hash(op, normalized_input)
    value_json  TEXT NOT NULL,
    taint       TEXT NOT NULL,
    source_hash TEXT,
    created_at  REAL NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE skills (
    id            TEXT PRIMARY KEY,     -- content hash
    name          TEXT NOT NULL,
    version       INTEGER NOT NULL,
    body          TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    status        TEXT NOT NULL,        -- candidate|shadow|promoted|demoted|rejected
    created_at    REAL NOT NULL,
    UNIQUE(name, version)
);

CREATE TABLE skill_trials (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id    TEXT NOT NULL REFERENCES skills(id),
    task_key    TEXT NOT NULL,          -- identifies the paired task
    arm         TEXT NOT NULL,          -- skill|control
    success     INTEGER NOT NULL,       -- 0 or 1
    score       REAL,                   -- optional continuous score
    paid_tokens INTEGER NOT NULL,
    free_tokens INTEGER NOT NULL,
    wall_ms     INTEGER NOT NULL,
    created_at  REAL NOT NULL
);

CREATE INDEX idx_trials_skill ON skill_trials(skill_id, task_key);

CREATE TABLE skill_invocations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id   TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    success    INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX idx_invocations_skill ON skill_invocations(skill_id);

CREATE TABLE calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    backend         TEXT NOT NULL,
    purpose         TEXT NOT NULL,
    -- D36: written when the call STARTS, so usage is NULL until it returns.
    -- A row whose usage never arrives is the record of a call that never
    -- returned - the stalled, the crashed, the killed - which the old
    -- write-on-return shape left out of the table entirely.
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    cost_usd        REAL,
    wall_ms         INTEGER,            -- set on return, or on an abort
    escalated       INTEGER NOT NULL DEFAULT 0,
    thinking        TEXT NOT NULL DEFAULT 'unknown',
    created_at      REAL NOT NULL,      -- the START (pre-D36 rows: the return)
    outcome         TEXT                -- NULL in flight or never ended;
                                        -- returned | stalled | error | interrupted
);

CREATE INDEX idx_calls_task ON calls(task_id);

CREATE TABLE monitor_flags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    severity    TEXT NOT NULL,
    finding     TEXT NOT NULL,
    created_at  REAL NOT NULL
);

CREATE TABLE approvals (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    step_id     TEXT,
    tool        TEXT NOT NULL,
    args_json   TEXT NOT NULL,
    preview     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL,          -- pending|approved|denied
    decided_at  REAL,
    created_at  REAL NOT NULL,
    -- When the resumed task ACTED on the decision. A decision nobody reads is
    -- a decision with no effect, which is what every approval was until
    -- 2026-09-13: see execute/loop.py `_release_decided`.
    consumed_at REAL
);

CREATE INDEX idx_approvals_status ON approvals(status);

CREATE TABLE review_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    step_id     TEXT,
    tool        TEXT NOT NULL,
    arg_taint   TEXT NOT NULL,
    verdict     TEXT NOT NULL,          -- approve|deny|escalate
    rationale   TEXT NOT NULL,
    policy_rule TEXT,
    backend     TEXT NOT NULL,
    created_at  REAL NOT NULL
);

CREATE INDEX idx_reviews_task ON review_decisions(task_id);

CREATE TABLE plans (
    id            TEXT NOT NULL,        -- content hash of the plan body
    task_id       TEXT NOT NULL REFERENCES tasks(id),
    body_json     TEXT NOT NULL,
    status        TEXT NOT NULL,        -- drafted|approved|rejected|superseded
    approved_hash TEXT,
    created_at    REAL NOT NULL,
    PRIMARY KEY (id, task_id)
);

CREATE INDEX idx_plans_task ON plans(task_id);

CREATE TABLE suites (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    owner       TEXT NOT NULL DEFAULT 'local',
    description TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    UNIQUE(owner, name)
);

CREATE TABLE suite_tasks (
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
    -- A regression here vetoes promotion outright (M9.2).
    catastrophic   INTEGER NOT NULL DEFAULT 0,
    position       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    UNIQUE(suite_id, task_key)
);

CREATE INDEX idx_suite_tasks ON suite_tasks(suite_id, position);

CREATE TABLE documents (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,          -- policy | grounding
    name       TEXT NOT NULL,
    owner      TEXT NOT NULL DEFAULT 'local',
    body       TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(owner, kind, name)
);

CREATE INDEX idx_documents_kind ON documents(kind, active);

CREATE TABLE document_history (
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

CREATE INDEX idx_dochist ON document_history(kind, name, replaced_at);

CREATE TABLE deviations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    step_id    TEXT NOT NULL,
    drift      REAL NOT NULL,
    action     TEXT NOT NULL,
    discovery  TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE VIRTUAL TABLE search_index USING fts5(
    body,
    source     UNINDEXED,      -- 'contract' | 'artifact'
    ref        UNINDEXED,      -- task id, or artifact content hash
    task_id    UNINDEXED,
    kind       UNINDEXED,
    created_at UNINDEXED,
    tokenize = 'porter unicode61'
);

CREATE TRIGGER trg_search_task_ai AFTER INSERT ON tasks
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at)
    VALUES (new.contract_json, 'contract', new.id, new.id, 'contract',
            new.created_at);
END;

CREATE TRIGGER trg_search_artifact_ai AFTER INSERT ON artifacts
WHEN new.kind IN ('answer', 'plan', 'doc', 'skill_draft')
BEGIN
    INSERT INTO search_index(body, source, ref, task_id, kind, created_at)
    VALUES (new.content, 'artifact', new.id, new.task_id, new.kind,
            new.created_at);
END;

CREATE TABLE channel_drops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel     TEXT NOT NULL,
    sender      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    body_len    INTEGER NOT NULL,
    created_at  REAL NOT NULL
);

CREATE INDEX idx_drops_created ON channel_drops(created_at);

CREATE TABLE channel_routes (
    task_id     TEXT PRIMARY KEY REFERENCES tasks(id),
    channel     TEXT NOT NULL,
    chat_id     TEXT NOT NULL,
    created_at  REAL NOT NULL
);

CREATE TABLE channel_updates (
    channel     TEXT NOT NULL,
    update_id   INTEGER NOT NULL,
    seen_at     REAL NOT NULL,
    PRIMARY KEY (channel, update_id)
);

CREATE TABLE sessions (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(id),
    parent_id       TEXT REFERENCES sessions(id),
    status          TEXT NOT NULL,          -- open | closed
    opened_reason   TEXT NOT NULL,          -- start | boundary
    seed_artifact   TEXT,                   -- what a boundary left the child
    memory_json     TEXT NOT NULL,          -- the tier-1 snapshot of its prefix
    created_at      REAL NOT NULL,
    closed_at       REAL
);

CREATE INDEX idx_sessions_task ON sessions(task_id);

CREATE UNIQUE INDEX idx_sessions_one_open
    ON sessions(task_id) WHERE status = 'open';

CREATE TRIGGER sessions_same_attempt
BEFORE INSERT ON sessions
WHEN NEW.parent_id IS NOT NULL
 AND (SELECT task_id FROM sessions WHERE id = NEW.parent_id) IS NOT NEW.task_id
BEGIN
    SELECT RAISE(ABORT, 'a session may only descend from a session of the same task');
END;

CREATE TABLE schedules (
    id            TEXT PRIMARY KEY,
    spec          TEXT NOT NULL,        -- five-field cron, local time
    contract_json TEXT NOT NULL,        -- the task each firing creates
    budget_json   TEXT NOT NULL,
    created_at    REAL NOT NULL,
    removed_at    REAL
);

CREATE TABLE schedule_firings (
    schedule_id   TEXT NOT NULL REFERENCES schedules(id),
    occurrence    INTEGER NOT NULL,     -- the slot's epoch, not when it ran
    outcome       TEXT NOT NULL,        -- fired | missed
    task_id       TEXT REFERENCES tasks(id),
    detail_json   TEXT NOT NULL,
    recorded_at   REAL NOT NULL,
    PRIMARY KEY (schedule_id, occurrence)
);

CREATE TABLE notifications (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES tasks(id),
    kind          TEXT NOT NULL,
    detail_json   TEXT NOT NULL,
    created_at    REAL NOT NULL,
    seen_at       REAL
);

