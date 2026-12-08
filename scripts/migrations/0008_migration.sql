DROP INDEX worklog_runner_start;
DROP INDEX worklog_runner_outcome;

CREATE TABLE worklog_v8 (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_id INTEGER REFERENCES step(id),
    origin_id INTEGER REFERENCES event(id),
    previous_status TEXT CHECK (
        previous_status IN ('pending', 'ready', 'running', 'succeeded', 'failed', 'interrupted')
    ),
    status TEXT CHECK (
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
    record_kind TEXT NOT NULL DEFAULT 'step_status' CHECK (
        record_kind IN ('step_status', 'accepted_item', 'handoff_diagnostic')
    ),
    item_type TEXT,
    item_key TEXT,
    item_direction TEXT CHECK (item_direction IN ('input', 'output')),
    retry_from_step_index INTEGER CHECK (retry_from_step_index >= 1),
    diagnostic_source_id INTEGER,
    diagnostic_stage TEXT CHECK (diagnostic_stage <> ''),
    diagnostic_result TEXT CHECK (diagnostic_result <> ''),
    diagnostic_process_id INTEGER CHECK (diagnostic_process_id > 0),
    diagnostic_codex_pid INTEGER CHECK (diagnostic_codex_pid > 0),
    diagnostic_exit_code INTEGER,
    diagnostic_lock_path TEXT,
    CHECK (
        (record_kind = 'step_status' AND step_id IS NOT NULL AND status IS NOT NULL
         AND item_type IS NULL AND item_key IS NULL AND item_direction IS NULL
         AND diagnostic_source_id IS NULL AND diagnostic_stage IS NULL
         AND diagnostic_result IS NULL AND diagnostic_process_id IS NULL
         AND diagnostic_codex_pid IS NULL AND diagnostic_exit_code IS NULL
         AND diagnostic_lock_path IS NULL)
        OR
        (record_kind = 'accepted_item' AND step_id IS NULL AND origin_id IS NULL
         AND previous_status IS NULL AND status IS NULL AND step_version IS NULL
         AND config_hash IS NULL AND duration_ns IS NULL AND inputs IS NULL AND outputs IS NULL
         AND error_category IS NULL AND attempt IS NULL AND retry_from_step_index IS NULL
         AND item_type IS NOT NULL AND item_key IS NOT NULL AND item_direction IS NOT NULL
         AND diagnostic_source_id IS NULL AND diagnostic_stage IS NULL
         AND diagnostic_result IS NULL AND diagnostic_process_id IS NULL
         AND diagnostic_codex_pid IS NULL AND diagnostic_exit_code IS NULL
         AND diagnostic_lock_path IS NULL)
        OR
        (record_kind = 'handoff_diagnostic' AND step_id IS NULL AND origin_id IS NULL
         AND previous_status IS NULL AND status IS NULL AND step_version IS NULL
         AND config_hash IS NULL AND duration_ns IS NULL AND inputs IS NULL AND outputs IS NULL
         AND error_category IS NULL AND item_type IS NULL AND item_key IS NULL
         AND item_direction IS NULL AND retry_from_step_index IS NULL
         AND step_index IS NOT NULL AND attempt IS NOT NULL
         AND diagnostic_stage IS NOT NULL AND diagnostic_result IS NOT NULL
         AND diagnostic_process_id IS NOT NULL)
    )
);

INSERT INTO worklog_v8 (
    id, run_id, step_id, origin_id, previous_status, status, changed_at,
    step_index, step_version, config_hash, duration_ns, inputs, outputs,
    error_category, attempt, record_kind
)
SELECT
    id, run_id, step_id, origin_id, previous_status, status, changed_at,
    step_index, step_version, config_hash, duration_ns, inputs, outputs,
    error_category, attempt, 'step_status'
FROM worklog;

INSERT INTO worklog_v8 (
    run_id, changed_at, step_index, attempt, record_kind,
    diagnostic_source_id, diagnostic_stage, diagnostic_result,
    diagnostic_process_id, diagnostic_codex_pid, diagnostic_exit_code, diagnostic_lock_path
)
SELECT
    run_id, occurred_at, step_index, attempt, 'handoff_diagnostic',
    id, stage, result, process_id, codex_pid, exit_code, lock_path
FROM run_diagnostic
ORDER BY id;

CREATE TABLE worklog_v8_diagnostic_check (
    copied INTEGER NOT NULL CHECK (copied = 1)
);
INSERT INTO worklog_v8_diagnostic_check (copied)
SELECT CASE WHEN
    (SELECT COUNT(*) FROM worklog_v8 WHERE record_kind = 'handoff_diagnostic')
    = (SELECT COUNT(*) FROM run_diagnostic)
THEN 1 ELSE 0 END;
DROP TABLE worklog_v8_diagnostic_check;

DROP TABLE worklog;
ALTER TABLE worklog_v8 RENAME TO worklog;
DROP TABLE run_diagnostic;

CREATE UNIQUE INDEX worklog_runner_start
    ON worklog (run_id, step_index, attempt)
    WHERE record_kind = 'step_status' AND origin_id IS NULL AND status = 'running';

CREATE UNIQUE INDEX worklog_runner_outcome
    ON worklog (run_id, step_index, attempt)
    WHERE record_kind = 'step_status' AND origin_id IS NULL
      AND status IN ('succeeded', 'failed', 'interrupted');

CREATE UNIQUE INDEX worklog_accepted_item
    ON worklog (run_id, item_type, item_key)
    WHERE record_kind = 'accepted_item';

CREATE INDEX worklog_by_run_recorded
    ON worklog (run_id, changed_at, id);

CREATE INDEX worklog_workflow_retry
    ON worklog (run_id, step_index, error_category)
    WHERE record_kind = 'step_status' AND retry_from_step_index IS NOT NULL;
