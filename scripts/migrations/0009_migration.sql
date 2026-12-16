ALTER TABLE worklog RENAME COLUMN diagnostic_codex_pid TO diagnostic_agent_pid;

ALTER TABLE worklog ADD COLUMN diagnostic_agent_harness TEXT CHECK (
    diagnostic_agent_harness IS NULL OR (
        record_kind = 'handoff_diagnostic' AND diagnostic_agent_harness IN ('codex', 'opencode')
    )
);

ALTER TABLE worklog ADD COLUMN diagnostic_agent_session_id TEXT CHECK (
    diagnostic_agent_session_id IS NULL OR (
        record_kind = 'handoff_diagnostic' AND diagnostic_agent_session_id <> ''
    )
);

UPDATE worklog
SET diagnostic_agent_harness = 'codex'
WHERE record_kind = 'handoff_diagnostic'
  AND (diagnostic_stage IN ('codex_started', 'codex_exit') OR diagnostic_agent_pid IS NOT NULL);
