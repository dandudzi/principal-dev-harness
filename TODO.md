# TODO

- [x] Research and plan observability and logging support.
  - Review how OpenCode identifies related log entries and how Prefect records workflow progress and failures. [OpenCode logs](https://opencode.ai/docs/troubleshooting/#read-logs) · [Prefect flow run events](https://www.prefect.io/docs/v3/api-ref/events/flow-run-events)
  - Define which events to log, how to link them to a run, and how to keep credentials and raw agent conversations out of logs.
  - Recommend a logging approach and write an implementation plan.
- [x] Research and plan workflow state management.
  - Identify the state the harness needs to track during each run.
  - Determine whether a run must resume after an interruption and which state must be saved for it to resume.
  - Recommend how to manage run state and write an implementation plan.
- [x] Record interactive handoff diagnostics.
  - Save checkpoints in the SQLite `run_diagnostic` table. Record the run ID, step, attempt, timestamp, and result for Codex exit, saved exit, automatic resume, lock acquisition, and the saved step outcome. On lock errors, include the lock path, the PID trying to acquire it, and the Codex child PID when available. Write diagnostics independently of the workflow lock.
  - Show the last successful handoff stage and the reason continuation stopped in `harness history`. Show `resume pending` in `harness list session` when the exit is saved and no process holds the lock. Keep step outcomes in `worklog` and use `event` for workflow messages.
  - Hold the interactive lock in another process after Codex exits. Verify that history explains why automatic resume stopped and that the session list shows `resume pending` after the lock is free.
- [x] Add shell tab completion for `harness` commands and options.
