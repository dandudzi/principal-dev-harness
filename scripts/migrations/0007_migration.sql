CREATE TABLE run_diagnostic (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_run(run_id),
    step_index INTEGER NOT NULL CHECK (step_index >= 1),
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    occurred_at TEXT NOT NULL,
    stage TEXT NOT NULL,
    result TEXT NOT NULL,
    process_id INTEGER NOT NULL CHECK (process_id > 0),
    codex_pid INTEGER CHECK (codex_pid > 0),
    exit_code INTEGER,
    lock_path TEXT
);

CREATE INDEX run_diagnostic_by_run ON run_diagnostic(run_id, id);
