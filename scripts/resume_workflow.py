import argparse
import logging
import sqlite3
from contextlib import chdir
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_harness import agent_tool_name
from database import (
    DATABASE_PATH,
    InteractiveHandoffState,
    ResumeState,
    ResumeStateUnavailable,
    UnsupportedSchema,
    abandon_interactive_handoff,
    apply_migrations,
    finish_workflow_run,
    load_interactive_handoff,
    load_resume_state,
    read_run_version,
    record_run_diagnostic,
    record_step_outcome,
    reopen_workflow_run,
)
from interactive import has_foreground_terminal, interactive_agent_harness
from main import InteractiveLaunchRequested, run_steps, utc_timestamp
from run_lock import RunLockError, guard_interactive_run, lock_run
from runtime import require_harness_version
from validate_workflow import ValidatedWorkflow, prepare_workflow
from workflow_recovery import resolve_items, unaccepted_inputs


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class InteractiveOutcome:
    status: str
    error_category: str | None = None
    outputs: dict[str, object] = field(default_factory=dict)
    paused: bool = False
    retry_from_step_index: int | None = None


def _load_unfinished_run(run_id: str) -> ResumeState:
    state = load_resume_state(run_id)
    if state is None:
        raise ValueError(f"Unknown run ID: {run_id}")
    require_harness_version(state.harness_version)
    if state.status == "succeeded":
        raise ValueError("Workflow run is already complete.")
    return state


def _apply_interactive_exit(
    workflow: ValidatedWorkflow, state: ResumeState, handoff: InteractiveHandoffState, harness: str,
) -> InteractiveOutcome:
    if handoff.launch_error is not None:
        return InteractiveOutcome("failed", handoff.launch_error)
    if handoff.exit_code is not None and (handoff.exit_code < 0 or handoff.exit_code == 130):
        return InteractiveOutcome("interrupted", "interrupted")
    if handoff.exit_code != 0:
        return InteractiveOutcome("failed", f"{harness}_exit_nonzero")
    if handoff.execution.step_index > len(workflow.steps):
        raise ResumeStateUnavailable("Interactive handoff has an invalid step index.")
    step = workflow.steps[handoff.execution.step_index - 1]
    context = replace(
        workflow.context, settings={**workflow.context.settings, **(state.settings or {})},
    )
    try:
        resolution = resolve_items(
            workflow, context, state.run_id, handoff.execution.step_index, "output", step.outputs,
        )
    except (OSError, ValueError):
        return InteractiveOutcome("failed", "interactive_output_invalid")
    if resolution.paused or resolution.retry_from_step_index is not None:
        return InteractiveOutcome(
            "interrupted", "output_unavailable", paused=resolution.paused,
            retry_from_step_index=resolution.retry_from_step_index,
        )
    outputs: dict[str, object] = {
        "files": [item.key for item in step.outputs if item.type == "file" and item not in resolution.unavailable],
    }
    if resolution.unavailable:
        outputs["accepted_missing"] = [
            {"type": item.type, "key": item.key} for item in resolution.unavailable
        ]
    return InteractiveOutcome("succeeded", outputs=outputs)


def _resume_from_directory(state: ResumeState) -> int | InteractiveLaunchRequested:
    config_path = Path(state.config_path)
    try:
        # A saved exit can be applied even if the agent is no longer installed.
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

    apply_migrations()
    handoff = load_interactive_handoff(state.run_id)
    if handoff is not None:
        if (
            handoff.execution.step_index != state.completed_steps + 1
            or handoff.execution.step_index > len(workflow.steps)
        ):
            raise ResumeStateUnavailable("Interactive handoff does not match saved progress.")
        if handoff.phase == "exited":
            step = workflow.steps[handoff.execution.step_index - 1]
            harness = interactive_agent_harness(workflow.context, step.config)
            tool = agent_tool_name(harness)
            outcome = _apply_interactive_exit(workflow, state, handoff, harness)
            if outcome.paused:
                if state.status == "running":
                    finish_workflow_run(state.run_id, "interrupted", utc_timestamp())
                record_run_diagnostic(
                    state.run_id, "resume_blocked", "Waiting for a decision about unavailable outputs.",
                    execution=handoff.execution,
                )
                LOGGER.error(
                    "Paused. %s exited before writing the required output. Run harness resume %s",
                    tool, state.run_id,
                )
                return 130
            if state.status != "running":
                reopen_workflow_run(state, utc_timestamp())
            status, error_category = outcome.status, outcome.error_category
            last_step = handoff.execution.step_index == len(workflow.steps)
            record_step_outcome(
                handoff.execution,
                status=status,
                changed_at=utc_timestamp(),
                duration_ns=handoff.duration_ns,
                inputs={}, outputs=outcome.outputs, error_category=error_category,
                finish_run=outcome.retry_from_step_index is None and (status != "succeeded" or last_step),
                handoff=handoff,
                retry_from_step_index=outcome.retry_from_step_index,
            )
            record_run_diagnostic(
                state.run_id, "step_outcome_saved", "saved", execution=handoff.execution,
            )
            position = f"[{handoff.execution.step_index}/{len(workflow.steps)}] {step.name}"
            message = f"{position} {status} in {handoff.duration_ns / 1_000_000_000:.3f} s"
            if error_category:
                message += f" ({error_category})"
            LOGGER.log(logging.INFO if status == "succeeded" else logging.ERROR, "%s", message)
            if outcome.retry_from_step_index is None and (status != "succeeded" or last_step):
                if status == "succeeded":
                    LOGGER.info("Workflow complete.")
                    return 0
                if status == "interrupted":
                    LOGGER.error("Paused. %s was interrupted. Run harness resume %s", tool, state.run_id)
                    return 130
                LOGGER.error("Workflow failed.")
                return 1
            state = _load_unfinished_run(state.run_id)
        else:
            if handoff.phase == "ready":
                context = replace(
                    workflow.context, settings={**workflow.context.settings, **(state.settings or {})},
                )
                try:
                    inputs_ready = not unaccepted_inputs(
                        context, workflow.steps[state.completed_steps].inputs, state.run_id,
                    )
                except (OSError, ValueError):
                    inputs_ready = False
                if inputs_ready:
                    if not has_foreground_terminal():
                        LOGGER.error("Paused. A terminal is required. Run harness resume %s", state.run_id)
                        return 130
                    return InteractiveLaunchRequested(state.run_id, handoff.launch_id)
            # The interactive guard prevents canceling a handoff with a live agent.
            if not abandon_interactive_handoff(handoff, utc_timestamp()):
                raise ResumeStateUnavailable("Interactive handoff could not be interrupted.")
            record_run_diagnostic(
                state.run_id, "step_outcome_saved", "saved", execution=handoff.execution,
            )
            state = _load_unfinished_run(state.run_id)

    reopen_workflow_run(state, utc_timestamp())
    LOGGER.info("Run resumed. Run ID %s", state.run_id)
    return run_steps(
        workflow, state.run_id, completed_steps=state.completed_steps, settings=state.settings,
    )


def resume_workflow(run_id: str, *, automatic: bool = False) -> int:
    saved_version = read_run_version(run_id)
    if saved_version is None:
        raise ValueError(f"Unknown run ID: {run_id}")
    require_harness_version(saved_version)

    record_run_diagnostic(run_id, "resume_started", "automatic" if automatic else "manual")
    try:
        # Match the launcher's lock order so only one process can adopt the handoff.
        with guard_interactive_run(DATABASE_PATH, run_id):
            with lock_run(DATABASE_PATH, run_id):
                record_run_diagnostic(run_id, "resume_locks_acquired", "acquired")
                state = _load_unfinished_run(run_id)
                if Path(state.checkout_path) != DATABASE_PATH.parent.parent:
                    raise ValueError("This run belongs to a different checkout.")
                try:
                    with chdir(state.working_directory):
                        outcome = _resume_from_directory(state)
                except OSError as error:
                    raise ValueError("Could not enter the original working directory.") from error
    except RunLockError as error:
        record_run_diagnostic(run_id, "resume_blocked", str(error), lock_path=error.path)
        raise
    except sqlite3.Error:
        record_run_diagnostic(run_id, "resume_blocked", "Could not read or update saved workflow state.")
        raise
    except ValueError:
        record_run_diagnostic(run_id, "resume_blocked", "Could not validate the saved workflow or run state.")
        raise
    if isinstance(outcome, InteractiveLaunchRequested):
        return outcome.launch()
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description="Resume a saved workflow run.")
    parser.add_argument("run_id", help="Workflow run ID")
    parser.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        raise SystemExit(resume_workflow(arguments.run_id, automatic=arguments.automatic))
    except FileNotFoundError:
        parser.exit(1, "Saved workflow database is unavailable.\n")
    except ResumeStateUnavailable as error:
        parser.exit(1, f"Resume state is unavailable for this run. {error}\n")
    except (RunLockError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except UnsupportedSchema as error:
        parser.exit(1, f"{error}\n")
    except sqlite3.Error:
        parser.exit(1, "Could not read or update saved workflow state.\n")
    except KeyboardInterrupt:
        parser.exit(130, "Workflow interrupted.\n")


if __name__ == "__main__":
    main()
