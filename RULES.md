# Architecture rules

- Make every database schema change through a migration file.
- Validate inputs at the start of each script. Stop immediately if validation fails.
- Select built-in workflow step handlers by `type`. Set `script_path` when a step needs a custom handler or its type has no built-in handler. The `command_line_input` handler collects the inputs declared in the workflow YAML.
- Start an independent session with the configured agent tool for each workflow step that uses an agent.
- Support every agent workflow feature in Codex and OpenCode. Add support for both in the same change when you add a feature.
- Make every workflow step idempotent. Retrying the same step in the same run must be safe after partial execution and must not duplicate changes the step already made.
- Keep resume local to the same machine and repository checkout. For resume, save only workflow state in the local SQLite database. Use the original work files in place.
- Store step inputs, outputs, and run context in files under the run directory set by `dir`. Pass file paths between steps. Use SQLite for orchestration state, run settings, and workflow messages. When SQLite or a workflow message refers to a context file, store only its path.
- Use the `event` table only for workflow messages that scripts and steps exchange, such as commands, domain events, and integration events.
- Store all run traces in `worklog`, including step outcomes, retry and skip decisions, and interactive handoff diagnostics. Write diagnostics without requiring the workflow lock. If a diagnostic write fails, preserve the workflow result and report its original error.
