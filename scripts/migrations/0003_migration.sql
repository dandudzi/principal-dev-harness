CREATE TABLE workflow_run (
    run_id TEXT PRIMARY KEY NOT NULL,
    config_path TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    step_count INTEGER NOT NULL CHECK (step_count >= 0),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('running', 'succeeded', 'failed', 'interrupted')
    ),
    CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE TABLE worklog_new (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_id INTEGER NOT NULL REFERENCES step(id),
    origin_id INTEGER REFERENCES event(id),
    previous_status TEXT CHECK (
        previous_status IN ('pending', 'ready', 'running', 'succeeded', 'failed', 'interrupted')
    ),
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'ready', 'running', 'succeeded', 'failed', 'interrupted')
    ),
    changed_at TEXT NOT NULL,
    step_index INTEGER CHECK (step_index >= 1),
    step_version TEXT,
    config_hash TEXT,
    duration_ns INTEGER CHECK (duration_ns >= 0),
    inputs TEXT CHECK (json_valid(inputs) AND json_type(inputs) = 'object'),
    outputs TEXT CHECK (json_valid(outputs) AND json_type(outputs) = 'object'),
    error_category TEXT
);

INSERT INTO worklog_new (
    id, run_id, step_id, origin_id, previous_status, status, changed_at
)
SELECT id, run_id, step_id, origin_id, previous_status, status, changed_at
FROM worklog;

DROP TABLE worklog;
ALTER TABLE worklog_new RENAME TO worklog;

CREATE UNIQUE INDEX worklog_runner_start
    ON worklog (run_id, step_index)
    WHERE origin_id IS NULL AND status = 'running';

CREATE UNIQUE INDEX worklog_runner_outcome
    ON worklog (run_id, step_index)
    WHERE origin_id IS NULL AND status IN ('succeeded', 'failed', 'interrupted');

