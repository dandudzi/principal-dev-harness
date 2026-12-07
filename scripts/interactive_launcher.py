"""Terminal handoff for the built-in interactive Codex workflow step."""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from time import monotonic_ns

from database import (
    DATABASE_PATH,
    ResumeState,
    claim_interactive_handoff,
    load_interactive_handoff,
    load_resume_state,
    record_interactive_exit,
)
from interactive import codex_command, has_foreground_terminal
from main import utc_timestamp
from run_lock import RunLockError, guard_interactive_run, lock_run
from validate_workflow import PROJECT_ROOT, prepare_workflow
from workflow_step import StepError


LOGGER = logging.getLogger(__name__)


def _load_command(state: ResumeState) -> list[str]:
    workflow = prepare_workflow(
        Path(state.config_path), state.cli_settings, expected_hash=state.config_hash,
    )
    if state.completed_steps >= len(workflow.steps):
        raise ValueError("Workflow run has no pending step.")
    step = workflow.steps[state.completed_steps]
    if not step.script.yields_terminal:
        raise ValueError("Pending step is not an interactive Codex step.")
    settings = {**workflow.context.settings, **(state.settings or {})}
    try:
        return codex_command(replace(workflow.context, settings=settings), step.config)
    except StepError as error:
        _, reason = error.diagnostic(workflow.context.setting_definitions)
        raise ValueError(reason or "Could not prepare Codex for the pending step.") from error


def launch_interactive(run_id: str, launch_id: str) -> int:
    if not has_foreground_terminal():
        LOGGER.error("Paused. A terminal is required. Run ./harness resume %s", run_id)
        return 130
    with guard_interactive_run(DATABASE_PATH, run_id) as guard:
        with lock_run(DATABASE_PATH, run_id):
            state = load_resume_state(run_id)
            if state is None or Path(state.checkout_path) != PROJECT_ROOT:
                raise ValueError("Could not find the saved run in this checkout.")
            handoff = load_interactive_handoff(run_id)
            if (
                handoff is None or handoff.phase != "ready" or handoff.launch_id != launch_id
                or handoff.execution.step_index != state.completed_steps + 1
            ):
                raise ValueError("This interactive handoff is no longer ready.")
            with chdir(state.working_directory):
                command = _load_command(state)
            if not claim_interactive_handoff(handoff):
                raise ValueError("Could not claim the ready interactive handoff.")
        started = monotonic_ns()
        error = None
        try:
            result = subprocess.run(
                command, cwd=PROJECT_ROOT, pass_fds=(guard.fileno(),), check=False,
            )
            exit_code = result.returncode
        except OSError:
            exit_code = None
            error = "codex_start_failed"
        duration = monotonic_ns() - started
        if not record_interactive_exit(
            handoff, exit_code=exit_code, launch_error=error,
            changed_at=utc_timestamp(), duration_ns=duration,
        ):
            raise RuntimeError("Could not save interactive Codex exit.")
    os.execv(sys.executable, [sys.executable, str(PROJECT_ROOT / "scripts" / "resume_workflow.py"), run_id])


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch a pending interactive workflow step.")
    parser.add_argument("run_id")
    parser.add_argument("launch_id")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        raise SystemExit(launch_interactive(arguments.run_id, arguments.launch_id))
    except (RunLockError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, f"Could not continue the interactive step. Run ./harness resume {arguments.run_id}\n")
    except KeyboardInterrupt:
        parser.exit(130, f"Interactive step interrupted. Run ./harness resume {arguments.run_id}\n")


if __name__ == "__main__":
    main()
