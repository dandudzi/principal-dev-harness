import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from database import DATABASE_PATH, ResumeState, UnsupportedSchema, read_resume_candidates
from interactive import Step as InteractiveStep
from parse_workflow import parse_workflow_document
from run_lock import run_is_active
from runtime import harness_version
from validate_workflow import read_workflow_file, script_path, workflow_context


SESSION_LIMIT = 10


def can_list_run(run: ResumeState) -> bool:
    try:
        path = Path(run.config_path).resolve()
        if not path.is_file() or not Path(run.working_directory).is_dir():
            return False
        if run_is_active(DATABASE_PATH, run.run_id):
            return False
        contents, _ = read_workflow_file(path, expected_hash=run.config_hash)
        workflow = parse_workflow_document(contents)
        if len(workflow["steps"]) != run.step_count:
            return False

        context = workflow_context(workflow["settings"], run.cli_settings, path)
        for reference in workflow["steps"]:
            config = workflow.get(reference[1:])
            if not isinstance(config, dict):
                return False
            if "script_path" in config:
                script_path(config, path.parent)
            elif config.get("type") == "interactive":
                InteractiveStep().validate(context, config)
    except (OSError, ValueError):
        return False
    return True


def list_sessions() -> None:
    count = 0
    with closing(read_resume_candidates(harness_version())) as candidates:
        for run, last_used, resume_pending in candidates:
            if not can_list_run(run):
                continue

            if count == 0:
                print(f"{'Last activity (UTC)':32}  {'Run ID':36}  {'Status':14}  {'Steps':>7}  Work name")
            name = (run.settings or {}).get("work-name") or run.cli_settings.get("work-name")
            progress = f"{run.completed_steps}/{run.step_count}"
            status = "resume pending" if resume_pending else run.status
            print(
                f"{last_used:32}  {run.run_id:36}  {status:14}  {progress:>7}  "
                f"{json.dumps(name) if name else '-'}"
            )
            count += 1
            if count == SESSION_LIMIT:
                break

    if count == 0:
        print("No resumable workflow runs in this project.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="harness list", description="Show recent resumable workflow runs.")
    parser.add_argument("resource", choices=("session",))
    parser.parse_args()
    try:
        list_sessions()
    except UnsupportedSchema as error:
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Could not list workflow runs. {error}\n")


if __name__ == "__main__":
    main()
