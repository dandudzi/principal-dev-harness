import argparse
import json
import sqlite3

from database import read_run_history


def _format_value(value: object) -> str:
    if value is None:
        return "-"
    return str(value)


def _format_duration(duration_ns: int | None) -> str:
    if duration_ns is None:
        return "-"
    return f"{duration_ns / 1_000_000_000:.3f} s"


def main() -> None:
    parser = argparse.ArgumentParser(description="Show saved workflow run history.")
    parser.add_argument("run_id", help="Workflow run ID")
    arguments = parser.parse_args()
    try:
        history = read_run_history(arguments.run_id)
    except FileNotFoundError:
        parser.exit(1, "Saved history database is unavailable.\n")
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "Could not read saved run history.\n")
    if history is None:
        parser.exit(1, f"Unknown run ID: {arguments.run_id}\n")

    run = history.run
    print(f"Run ID: {run['run_id']}")
    print(f"Status: {run['status']}")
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
    for step in history.steps:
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


if __name__ == "__main__":
    main()
