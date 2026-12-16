import argparse
import json
import sqlite3
from datetime import UTC, datetime

from agent_harness import agent_tool_name
from database import UnsupportedSchema, read_run_history


def _format_value(value: object) -> str:
    if value is None:
        return "-"
    return str(value)


def _format_duration(duration_ns: int | None) -> str:
    if duration_ns is None:
        return "-"
    return f"{duration_ns / 1_000_000_000:.3f} s"


def _history_time(timestamp: str) -> tuple[bool, datetime]:
    try:
        recorded_at = datetime.fromisoformat(timestamp)
    except ValueError:
        return True, datetime.min.replace(tzinfo=UTC)
    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=UTC)
    return False, recorded_at


def _format_diagnostic(entry: dict) -> str:
    stage = entry["stage"]
    result = entry["result"]
    harness = entry.get("agent_harness")
    agent = agent_tool_name(harness)
    if stage in {"codex_exit", "agent_exit"}:
        if entry["exit_code"] is None:
            return f"{agent} could not start ({result})."
        return f"{agent} exited with code {entry['exit_code']}."
    if stage == "agent_session_created":
        session_id = entry.get("agent_session_id")
        if session_id is not None:
            return f"{agent} session created: {session_id}."
        return f"{agent} session created."
    if stage == "agent_started":
        return f"{agent} started."
    if stage == "exit_saved":
        return f"{agent_tool_name(harness or 'codex')} result saved."
    if stage == "resume_started":
        return f"{result.capitalize()} resume started."
    if stage in {"agent_launch_blocked", "launch_blocked", "resume_blocked"}:
        message = f"Continuation stopped: {result}"
        if entry["lock_path"] is not None:
            message += f" Lock: {entry['lock_path']}; requesting PID: {entry['process_id']}"
            if entry.get("agent_pid") is not None:
                message += f"; {agent} PID: {entry['agent_pid']}"
        return message
    return {
        "codex_started": "Codex started.",
        "resume_locks_acquired": "Resume acquired the workflow locks.",
        "step_outcome_saved": "Interactive step outcome saved.",
    }.get(stage, f"{stage}: {result}")


def _agent_for_handoff(history) -> str | None:
    """Return only the harness recorded for this exact handoff attempt."""
    if history.handoff is None:
        return None
    for entry in reversed(history.diagnostics):
        if (
            entry.get("step_index") == history.handoff.execution.step_index
            and entry.get("attempt") == history.handoff.execution.attempt
        ):
            harness = entry.get("agent_harness")
            if harness is not None:
                return agent_tool_name(harness)
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Show saved workflow run history.")
    parser.add_argument("run_id", help="Workflow run ID")
    arguments = parser.parse_args()
    try:
        history = read_run_history(arguments.run_id)
    except FileNotFoundError:
        parser.exit(1, "Saved history database is unavailable.\n")
    except UnsupportedSchema as error:
        parser.exit(1, f"{error}\n")
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "Could not read saved run history.\n")
    if history is None:
        parser.exit(1, f"Unknown run ID: {arguments.run_id}\n")

    run = history.run
    print(f"Run ID: {run['run_id']}")
    print(f"Status: {run['status']}")
    print(f"Harness version: {run['harness_version'] or 'unknown'}")
    if run["status"] == "running":
        print("Last recorded status: running")
    if history.legacy_settings_only:
        print("History: settings-only run created before observability tracking")
    else:
        print(f"Config path: {_format_value(run['config_path'])}")
        print(f"Config hash: {_format_value(run['config_hash'])}")
        print(f"Steps: {_format_value(run['step_count'])}")
        print(f"Started: {_format_value(run['started_at'])}")
        print(f"Finished: {_format_value(run['finished_at'])}")
    if history.settings_saved:
        print("Settings: saved")
    if history.handoff is not None:
        print(f"Interactive handoff: {history.handoff.phase}")
        if history.handoff.phase == "exited":
            saved_exit = history.handoff.launch_error or f"exit code {history.handoff.exit_code}"
            agent = _agent_for_handoff(history) or "agent"
            print(f"Saved {agent} result: {saved_exit}")
    entries = [
        (step["changed_at"], 0, step["id"], "step", step)
        for step in history.steps
    ]
    entries.extend(
        (entry["changed_at"], 1, entry["id"], "accepted", entry)
        for entry in history.accepted_items
    )
    entries.extend(
        (entry["occurred_at"], 2, entry["id"], "diagnostic", entry)
        for entry in history.diagnostics
    )
    displayed_sessions = set()
    for _, _, _, kind, entry in sorted(entries, key=lambda row: (_history_time(row[0]), row[1], row[2])):
        if kind == "accepted":
            print(
                f"[{_format_value(entry['step_index'])}] accepted missing "
                f"{entry['item_direction']} {entry['item_type']} {entry['item_key']}"
            )
            continue
        if kind == "diagnostic":
            message = _format_diagnostic(entry)
            if session_id := entry.get("agent_session_id"):
                session = (entry["step_index"], entry["attempt"], session_id)
                if session not in displayed_sessions:
                    displayed_sessions.add(session)
                    if entry["stage"] != "agent_session_created":
                        message += f" {agent_tool_name(entry.get('agent_harness'))} session: {session_id}."
            print(f"[{entry['occurred_at']}] [step {entry['step_index']}, attempt {entry['attempt']}] {message}")
            continue
        step = entry
        position = _format_value(step['step_index'])
        version = _format_value(step['step_version'])
        duration = _format_duration(step["duration_ns"])
        attempt = step.get("attempt")
        attempt_text = f" attempt {attempt}" if attempt is not None else ""
        print(
            f"[{position}] {step['step_name']} version {version}: {step['status']} "
            f"({duration}{attempt_text})"
        )
        if step['inputs'] is not None:
            print(f"  inputs: {json.dumps(step['inputs'], sort_keys=True)}")
        if step['outputs'] is not None:
            print(f"  outputs: {json.dumps(step['outputs'], sort_keys=True)}")
        if step['error_category'] is not None:
            print(f"  error: {step['error_category']}")
        if step.get("retry_from_step_index") is not None:
            print(f"  Approved retry from step {step['retry_from_step_index']}.")


if __name__ == "__main__":
    main()
