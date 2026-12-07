CREATE TABLE workflow_interactive_handoff (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES workflow_run(run_id),
    step_index INTEGER NOT NULL CHECK (step_index >= 1),
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    launch_id TEXT NOT NULL UNIQUE,
    phase TEXT NOT NULL CHECK (phase IN ('ready', 'launched', 'exited')),
    exit_event_id INTEGER UNIQUE REFERENCES event(id),
    duration_ns INTEGER CHECK (duration_ns >= 0),
    CHECK (
        (phase = 'exited' AND exit_event_id IS NOT NULL AND duration_ns IS NOT NULL)
        OR (phase IN ('ready', 'launched') AND exit_event_id IS NULL AND duration_ns IS NULL)
    )
);
