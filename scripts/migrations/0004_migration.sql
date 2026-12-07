CREATE TABLE worklog_v4 (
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
    error_category TEXT,
    attempt INTEGER CHECK (attempt >= 1),
    CHECK (
        origin_id IS NOT NULL OR step_index IS NULL OR attempt IS NOT NULL
    )
);

INSERT INTO worklog_v4 (
    id, run_id, step_id, origin_id, previous_status, status, changed_at,
    step_index, step_version, config_hash, duration_ns, inputs, outputs,
    error_category, attempt
)
SELECT
    id, run_id, step_id, origin_id, previous_status, status, changed_at,
    step_index, step_version, config_hash, duration_ns, inputs, outputs,
    error_category,
    CASE WHEN origin_id IS NULL AND step_index IS NOT NULL THEN 1 END
FROM worklog;

DROP TABLE worklog;
ALTER TABLE worklog_v4 RENAME TO worklog;

CREATE UNIQUE INDEX worklog_runner_start
    ON worklog (run_id, step_index, attempt)
    WHERE origin_id IS NULL AND status = 'running';

CREATE UNIQUE INDEX worklog_runner_outcome
    ON worklog (run_id, step_index, attempt)
    WHERE origin_id IS NULL AND status IN ('succeeded', 'failed', 'interrupted');

CREATE TABLE workflow_run_state (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES workflow_run(run_id),
    checkout_path TEXT NOT NULL,
    working_directory TEXT NOT NULL,
    cli_settings TEXT NOT NULL CHECK (json_valid(cli_settings) AND json_type(cli_settings) = 'object'),
    completed_steps INTEGER NOT NULL CHECK (completed_steps >= 0)
);

CREATE TABLE workflow_step_session (
    run_id TEXT NOT NULL REFERENCES workflow_run_state(run_id),
    step_index INTEGER NOT NULL CHECK (step_index >= 1),
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (run_id, step_index)
);
