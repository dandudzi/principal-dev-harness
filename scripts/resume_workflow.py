import argparse
import logging
import sqlite3
import stat
from contextlib import chdir
from dataclasses import replace
from pathlib import Path

from database import (
    DATABASE_PATH,
    InteractiveHandoffState,
    ResumeState,
    ResumeStateUnavailable,
    abandon_interactive_handoff,
    load_interactive_handoff,
    load_resume_state,
    record_step_outcome,
    reopen_workflow_run,
)
from interactive import has_foreground_terminal, resolve_run_directory, resolved_output_paths
from main import InteractiveLaunchRequested, run_steps, utc_timestamp
from run_lock import RunLockError, guard_interactive_run, lock_run
from validate_workflow import PROJECT_ROOT, ValidatedWorkflow, prepare_workflow


LOGGER = logging.getLogger(__name__)
INTERACTIVE_PAUSE_REASONS = {
    "interactive_output_missing": "Codex exited before writing the required output.",
    "interactive_output_empty": "Codex exited with an empty output file.",
}


def _load_unfinished_run(run_id: str) -> ResumeState:
    state = load_resume_state(run_id)
    if state is None:
        raise ValueError(f"Unknown run ID: {run_id}")
    if state.status == "succeeded":
        raise ValueError("Workflow run is already complete.")
    return state


def _apply_interactive_exit(
    workflow: ValidatedWorkflow, state: ResumeState, handoff: InteractiveHandoffState,
) -> tuple[str, str | None, dict[str, object]]:
    if handoff.launch_error is not None:
        return "failed", handoff.launch_error, {}
    if handoff.exit_code is not None and (handoff.exit_code < 0 or handoff.exit_code == 130):
        return "interrupted", "interrupted", {}
    if handoff.exit_code != 0:
        return "failed", "codex_exit_nonzero", {}
    if handoff.execution.step_index > len(workflow.steps):
        raise ResumeStateUnavailable("Interactive handoff has an invalid step index.")
    step = workflow.steps[handoff.execution.step_index - 1]
    context = replace(
        workflow.context, settings={**workflow.context.settings, **(state.settings or {})},
    )
    try:
        directory = resolve_run_directory(context)
        files = resolved_output_paths(context, step.config)
        relative = []
        for file in files:
            output = file.output.stat()
            if not stat.S_ISREG(output.st_mode):
                return "failed", "interactive_output_invalid", {}
            if output.st_size == 0:
                return "interrupted", "interactive_output_empty", {}
            relative.append(file.output.relative_to(directory).as_posix())
    except FileNotFoundError:
        return "interrupted", "interactive_output_missing", {}
    except (OSError, ValueError):
        return "failed", "interactive_output_invalid", {}
    return "succeeded", None, {"files": relative}


def _resume_from_directory(state: ResumeState) -> int | InteractiveLaunchRequested:
    config_path = Path(state.config_path)
    try:
        workflow = prepare_workflow(config_path, state.cli_settings, expected_hash=state.config_hash)
    except OSError as error:
        raise ValueError(f"Could not read the original workflow file {config_path}.") from error
    except ValueError as error:
        raise ValueError(f"{config_path}: {error}") from error

    if len(workflow.steps) != state.step_count:
        raise ResumeStateUnavailable("Saved step count does not match the workflow.")
    settings_step_completed = any(
        step.script.saves_run_settings for step in workflow.steps[:state.completed_steps]
    )
    if settings_step_completed and state.settings is None:
        raise ResumeStateUnavailable("Saved run settings are missing.")

    handoff = load_interactive_handoff(state.run_id)
    if handoff is not None:
        if handoff.execution.step_index != state.completed_steps + 1:
            raise ResumeStateUnavailable("Interactive handoff does not match saved progress.")
        if handoff.phase == "exited":
            status, error_category, outputs = _apply_interactive_exit(workflow, state, handoff)
            record_step_outcome(
                handoff.execution,
                status=status,
                changed_at=utc_timestamp(),
                duration_ns=handoff.duration_ns,
                inputs={}, outputs=outputs, error_category=error_category,
                finish_run=status != "succeeded" or handoff.execution.step_index == len(workflow.steps),
                handoff=handoff,
            )
            name = workflow.steps[handoff.execution.step_index - 1].name
            position = f"[{handoff.execution.step_index}/{len(workflow.steps)}] {name}"
            message = f"{position} {status} in {handoff.duration_ns / 1_000_000_000:.3f} s"
            if error_category:
                message += f" ({error_category})"
            LOGGER.log(logging.INFO if status == "succeeded" else logging.ERROR, "%s", message)
            if status != "succeeded" or handoff.execution.step_index == len(workflow.steps):
                if status == "succeeded":
                    LOGGER.info("Workflow complete.")
                    return 0
                if status == "interrupted":
                    reason = INTERACTIVE_PAUSE_REASONS.get(error_category, "Codex was interrupted.")
                    LOGGER.error("Paused. %s Run ./harness resume %s", reason, state.run_id)
                    return 130
                LOGGER.error("Workflow failed.")
                return 1
            state = _load_unfinished_run(state.run_id)
        elif handoff.phase == "ready":
            if not has_foreground_terminal():
                LOGGER.error("Paused. A terminal is required. Run ./harness resume %s", state.run_id)
                return 130
            return InteractiveLaunchRequested(state.run_id, handoff.launch_id)
        else:
            # `resume_workflow` already owns the interactive guard.  A
            # launched row therefore has no surviving Codex child and can be
            # recovered as an interrupted attempt.
            if not abandon_interactive_handoff(handoff, utc_timestamp()):
                raise ResumeStateUnavailable("Interactive handoff could not be interrupted.")
            state = _load_unfinished_run(state.run_id)

    reopen_workflow_run(state, utc_timestamp())
    LOGGER.info("Run resumed. Run ID %s", state.run_id)
    return run_steps(
        workflow, state.run_id, completed_steps=state.completed_steps, settings=state.settings,
    )


def resume_workflow(run_id: str) -> int:
    if not DATABASE_PATH.is_file():
        raise FileNotFoundError("workflow database does not exist")
    # Use the same order as the launcher.  This fails immediately while an
    # inherited Codex guard is live, before SQLite can block on another writer.
    with guard_interactive_run(DATABASE_PATH, run_id):
        with lock_run(DATABASE_PATH, run_id):
            state = _load_unfinished_run(run_id)
            if Path(state.checkout_path) != PROJECT_ROOT:
                raise ValueError("This run belongs to a different checkout.")
            try:
                with chdir(state.working_directory):
                    outcome = _resume_from_directory(state)
            except OSError as error:
                raise ValueError("Could not enter the original working directory.") from error
    if isinstance(outcome, InteractiveLaunchRequested):
        return outcome.launch()
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description="Resume a saved workflow run.")
    parser.add_argument("run_id", help="Workflow run ID")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        raise SystemExit(resume_workflow(arguments.run_id))
    except FileNotFoundError:
        parser.exit(1, "Saved workflow database is unavailable.\n")
    except ResumeStateUnavailable as error:
        parser.exit(1, f"Resume state is unavailable for this run. {error}\n")
    except (RunLockError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except sqlite3.Error:
        parser.exit(1, "Could not read or update saved workflow state.\n")
    except KeyboardInterrupt:
        parser.exit(130, "Workflow interrupted.\n")


if __name__ == "__main__":
    main()
