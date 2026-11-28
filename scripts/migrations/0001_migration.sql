CREATE TABLE IF NOT EXISTS step (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    config_path TEXT NOT NULL,
    last_used_version TEXT,
    config_hash TEXT,
    CHECK ((last_used_version IS NULL) = (config_hash IS NULL))
);

CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('Command', 'DomainEvent', 'IntegrationEvent')),
    name TEXT NOT NULL,
    payload TEXT NOT NULL CHECK (json_valid(payload) AND json_type(payload) = 'object'),
    occurred_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worklog (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_id INTEGER NOT NULL REFERENCES step(id),
    origin_id INTEGER NOT NULL REFERENCES event(id),
    previous_status TEXT CHECK (previous_status IN ('pending', 'ready', 'running', 'succeeded', 'failed')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'ready', 'running', 'succeeded', 'failed')),
    changed_at TEXT NOT NULL
);
