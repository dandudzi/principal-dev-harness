"""Terminal handoff for the built-in interactive Codex workflow step."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from time import monotonic_ns
from typing import IO

from codex_skills import ensure_available
from database import (
    DATABASE_PATH,
    InteractiveHandoffState,
    ResumeState,
    UnsupportedSchema,
    abandon_interactive_handoff,
    claim_interactive_handoff,
    load_interactive_handoff,
    load_resume_state,
    read_accepted_items,
    record_interactive_exit,
    record_run_diagnostic,
)
from interactive import codex_command, has_foreground_terminal
from main import utc_timestamp
from run_lock import RunLockError, guard_interactive_run, lock_run
from runtime import RUNTIME_DIRECTORY, require_harness_version
from validate_workflow import prepare_workflow
from workflow_recovery import unaccepted_inputs
from workflow_step import StepError


LOGGER = logging.getLogger(__name__)


class UnavailableLaunchInputs(ValueError):
    """A required input disappeared before the interactive launch."""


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
        context = replace(workflow.context, settings=settings)
        ensure_available(context, step.config, step.name)
        if unaccepted_inputs(context, step.inputs, state.run_id):
            raise UnavailableLaunchInputs()
        return codex_command(context, step.config, accepted_missing=read_accepted_items(state.run_id))
    except StepError as error:
        _, reason = error.diagnostic(workflow.context.setting_definitions)
        raise ValueError(reason or "Could not prepare Codex for the pending step.") from error


def _run_codex(
    state: ResumeState, handoff: InteractiveHandoffState, command: list[str], guard: IO[str],
) -> None:
    started = monotonic_ns()
    error = None
    codex_pid = None
    try:
        with subprocess.Popen(command, cwd=state.working_directory, pass_fds=(guard.fileno(),)) as codex:
            codex_pid = codex.pid
            try:
                record_run_diagnostic(
                    state.run_id, "codex_started", "started", execution=handoff.execution, codex_pid=codex_pid,
                )
                exit_code = codex.wait()
            except BaseException:
                codex.kill()
                raise
    except OSError:
        exit_code = None
        error = "codex_start_failed"
    duration = monotonic_ns() - started
    record_run_diagnostic(
        state.run_id, "codex_exit", error or "observed", execution=handoff.execution,
        codex_pid=codex_pid, exit_code=exit_code,
    )
    try:
        if not record_interactive_exit(
            handoff, exit_code=exit_code, launch_error=error,
            changed_at=utc_timestamp(), duration_ns=duration,
        ):
            raise RuntimeError("Could not save interactive Codex exit.")
    except (RuntimeError, sqlite3.Error):
        record_run_diagnostic(
            state.run_id, "resume_blocked", "Could not save the Codex result.", execution=handoff.execution,
        )
        raise
    record_run_diagnostic(state.run_id, "exit_saved", "saved", execution=handoff.execution)
    # A surviving child can still hold an inherited descriptor.
    try:
        fcntl.flock(guard, fcntl.LOCK_UN)
    except OSError:
        record_run_diagnostic(
            state.run_id, "resume_blocked", "Could not release the interactive workflow lock.",
            execution=handoff.execution, lock_path=Path(guard.name),
        )
        raise


def launch_interactive(run_id: str, launch_id: str) -> int:
    if not has_foreground_terminal():
        LOGGER.error("Paused. A terminal is required. Run harness resume %s", run_id)
        return 130
    with guard_interactive_run(DATABASE_PATH, run_id) as guard:
        with lock_run(DATABASE_PATH, run_id):
            state = load_resume_state(run_id)
            if state is None or Path(state.checkout_path) != DATABASE_PATH.parent.parent:
                raise ValueError("Could not find the saved run in this checkout.")
            require_harness_version(state.harness_version)
            handoff = load_interactive_handoff(run_id)
            if (
                handoff is None or handoff.phase != "ready" or handoff.launch_id != launch_id
                or handoff.execution.step_index != state.completed_steps + 1
            ):
                raise ValueError("This interactive handoff is no longer ready.")
            try:
                with chdir(state.working_directory):
                    command = _load_command(state)
            except UnavailableLaunchInputs:
                if not abandon_interactive_handoff(handoff, utc_timestamp()):
                    raise ValueError("Could not cancel the unlaunched interactive handoff.")
                command = None
            else:
                if not claim_interactive_handoff(handoff):
                    raise ValueError("Could not claim the ready interactive handoff.")
        if command is not None:
            _run_codex(state, handoff, command, guard)
    try:
        os.execv(
            sys.executable,
            [sys.executable, str(RUNTIME_DIRECTORY / "resume_workflow.py"), run_id, "--automatic"],
        )
    except OSError:
        record_run_diagnostic(
            run_id, "resume_blocked", "Could not start automatic resume.", execution=handoff.execution,
        )
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch a pending interactive workflow step.")
    parser.add_argument("run_id")
    parser.add_argument("launch_id")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        raise SystemExit(launch_interactive(arguments.run_id, arguments.launch_id))
    except RunLockError as error:
        record_run_diagnostic(
            arguments.run_id, "launch_blocked", str(error),
            launch_id=arguments.launch_id, lock_path=error.path,
        )
        parser.exit(1, f"{error}\n")
    except (UnsupportedSchema, ValueError, RuntimeError) as error:
        record_run_diagnostic(
            arguments.run_id, "launch_blocked", str(error), launch_id=arguments.launch_id,
        )
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, f"Could not continue the interactive step. Run harness resume {arguments.run_id}\n")
    except KeyboardInterrupt:
        parser.exit(130, f"Interactive step interrupted. Run harness resume {arguments.run_id}\n")


if __name__ == "__main__":
    main()
