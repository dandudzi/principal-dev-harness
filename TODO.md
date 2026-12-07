# TODO

- [x] Research and plan observability and logging support.
  - Review how OpenCode identifies related log entries and how Prefect records workflow progress and failures. [OpenCode logs](https://opencode.ai/docs/troubleshooting/#read-logs) · [Prefect flow run events](https://www.prefect.io/docs/v3/api-ref/events/flow-run-events)
  - Define which events to log, how to link them to a run, and how to keep credentials and raw agent conversations out of logs.
  - Recommend a logging approach and write an implementation plan.
- [x] Research and plan workflow state management.
  - Identify the state the harness needs to track during each run.
  - Determine whether a run must resume after an interruption and which state must be saved for it to resume.
  - Recommend how to manage run state and write an implementation plan.
