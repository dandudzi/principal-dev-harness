import argparse
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from agent_harness import agent_tool_name
from database import (
    DATABASE_PATH,
    RunOutcomeWriteError,
    UnsupportedSchema,
    create_workflow_run,
    finish_workflow_run,
    record_step_outcome,
    record_step_start,
)
from command_line_input import BuiltInStep as CommandLineInputStep
from run_lock import RunLockError, lock_run
from runtime import RUNTIME_DIRECTORY, harness_version
from setup import setup
from validate_workflow import ValidatedWorkflow, add_workflow_arguments, prepare_workflow
from workflow_recovery import resolve_items
from workflow_step import InteractiveHandoff, RunContext, StepAgentSession, StepError, StepObservation


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class InteractiveLaunchRequested:
    run_id: str
    launch_id: str

    def launch(self) -> int:
        launcher = RUNTIME_DIRECTORY / "interactive_launcher.py"
        try:
            os.execv(sys.executable, [sys.executable, str(launcher), self.run_id, self.launch_id])
        except OSError:
            LOGGER.error("Could not start the terminal launcher. Run harness resume %s", self.run_id)
            return 1


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat()


def run_workflow(workflow: ValidatedWorkflow, *, print_run_id: bool) -> int:
    run_id = str(uuid4())
    with lock_run(DATABASE_PATH, run_id):
        try:
            create_workflow_run(
                run_id, str(workflow.config_path), workflow.config_hash, len(workflow.steps),
                utc_timestamp(), harness_version=harness_version(),
                checkout_path=str(DATABASE_PATH.parent.parent), working_directory=str(Path.cwd()),
                cli_settings=workflow.context.cli_inputs,
            )
        except sqlite3.Error:
            LOGGER.error("Could not save workflow progress (run start).")
            return 1
        LOGGER.info("Run started. Run ID %s", run_id)
        if print_run_id:
            print(run_id, flush=True)
        outcome = run_steps(workflow, run_id)
    if isinstance(outcome, InteractiveLaunchRequested):
        return outcome.launch()
    return outcome


def _missing_context_file(error: FileNotFoundError, context: RunContext) -> str | None:
    directory = context.settings.get("dir")
    if not isinstance(directory, str) or not directory or not isinstance(error.filename, str):
        return None
    try:
        base = context.workflow_path.parent if context.workflow_path is not None else Path.cwd()
        relative = Path(error.filename).resolve().relative_to((base / directory).resolve())
    except (OSError, ValueError):
        return None
    return f"Required context file {relative.as_posix()!r} is missing from the run directory."


def run_steps(
    workflow: ValidatedWorkflow, run_id: str, *, completed_steps: int = 0,
    settings: dict[str, str] | None = None,
) -> int | InteractiveLaunchRequested:
    context = replace(
        workflow.context, run_id=run_id,
        settings=workflow.context.settings if settings is None else {
            **workflow.context.settings, **settings,
        },
    )
    total = len(workflow.steps)
    write_stage = "step start"

    try:
        index = completed_steps + 1
        while index <= total:
            step = workflow.steps[index - 1]
            position = f"[{index}/{total}] {step.name}"
            observation = StepObservation()
            status, error_category, detail = "succeeded", None, None
            run_settings = None
            write_stage = "step start"
            if step.inputs:
                write_stage = "input decision"
                checked_at = utc_timestamp()
                started = monotonic_ns()
                retry_from = None
                unavailable = ()
                try:
                    resolution = resolve_items(workflow, context, run_id, index, "input", step.inputs)
                    retry_from = resolution.retry_from_step_index
                    unavailable = resolution.unavailable
                    if resolution.paused or retry_from is not None:
                        status, error_category = "interrupted", "input_unavailable"
                except (OSError, ValueError):
                    status, error_category = "failed", "invalid_step_input"
                if error_category is not None:
                    write_stage = "step start"
                    execution = record_step_start(run_id, step.name, index, checked_at)
                    write_stage = "step outcome"
                    record_step_outcome(
                        execution, status=status, changed_at=utc_timestamp(),
                        duration_ns=monotonic_ns() - started,
                        inputs={"unavailable": [{"type": item.type, "key": item.key} for item in unavailable]},
                        outputs={},
                        error_category=error_category, finish_run=retry_from is None,
                        retry_from_step_index=retry_from,
                    )
                    if retry_from is not None:
                        index = retry_from
                        continue
                    if status == "interrupted":
                        LOGGER.error("Paused. Run harness resume %s", run_id)
                        return 130
                    LOGGER.error("%s failed (%s).", position, error_category)
                    return 1
                write_stage = "step start"
            interactive = step.script.yields_terminal
            terminal_available = True
            if interactive:
                from interactive import has_foreground_terminal
                terminal_available = has_foreground_terminal()
            # Generic steps retain the old durable start-before-run behavior.
            # An interactive preflight is special: do not leave a ready
            # handoff if resolving its files fails before it can yield.
            execution = None
            if not interactive or not terminal_available:
                execution = record_step_start(run_id, step.name, index, utc_timestamp())
            handoff_context = None

            LOGGER.info("%s started", position)
            started = monotonic_ns()
            try:
                if interactive and not terminal_available:
                    raise StepError("terminal_required")
                step_context = replace(
                    context, observation=observation, step_index=index,
                    agent_session=StepAgentSession(run_id, index),
                )
                next_context = step.script.run(step_context, step.config)
                if isinstance(next_context, InteractiveHandoff):
                    if not interactive or next_context.context.run_id != run_id:
                        raise StepError("invalid_step_result")
                    handoff_context = next_context.context
                elif (
                    not isinstance(next_context, RunContext)
                    or next_context.run_id != run_id
                    or not isinstance(next_context.settings, dict)
                    or not all(
                        isinstance(key, str) and isinstance(value, str)
                        for key, value in next_context.settings.items()
                    )
                ):
                    raise StepError("invalid_step_result")
                if handoff_context is None:
                    context = next_context
                if handoff_context is None and step.script.saves_run_settings:
                    run_settings = (
                        {name: value for name, value in context.settings.items()
                         if name in context.setting_definitions}
                        if isinstance(step.script, CommandLineInputStep) else context.settings
                    )
            except KeyboardInterrupt:
                status, error_category = "interrupted", "interrupted"
            except StepError as error:
                status = "interrupted" if error.reason == "terminal_required" else "failed"
                error_category, detail = StepError.diagnostic(error, context.setting_definitions)
            except FileNotFoundError as error:
                detail = _missing_context_file(error, context)
                status, error_category = "failed", "context_file_missing" if detail else "step_failed"
            except (Exception, SystemExit):
                status, error_category = "failed", "step_failed"

            if handoff_context is not None:
                from interactive import interactive_agent_harness

                # This write is intentionally outside the broad step-error
                # handler.  A persistence failure must not become a false
                # script failure with a dangling ready handoff.
                launch_id = str(uuid4())
                record_step_start(
                    run_id, step.name, index, utc_timestamp(),
                    interactive_launch_id=launch_id,
                )
                tool = agent_tool_name(interactive_agent_harness(handoff_context, step.config))
                LOGGER.info("%s waiting for terminal %s session", position, tool)
                return InteractiveLaunchRequested(run_id, launch_id)

            duration_ns = monotonic_ns() - started
            if execution is None:
                # The interactive preflight failed, so its attempt is a normal
                # interrupted/failed record without a pending handoff.
                execution = record_step_start(run_id, step.name, index, utc_timestamp())
            write_stage = "step outcome"
            record_step_outcome(
                execution,
                status=status,
                changed_at=utc_timestamp(),
                duration_ns=duration_ns,
                inputs=observation.inputs,
                outputs=observation.outputs,
                error_category=error_category,
                finish_run=index == total or status != "succeeded",
                run_settings=run_settings,
            )
            message = f"{position} {status} in {duration_ns / 1_000_000_000:.3f} s"
            if error_category:
                message += f" ({error_category})"
            if detail:
                message += f": {detail}"
            LOGGER.log(logging.INFO if status == "succeeded" else logging.ERROR, "%s", message)
            if status == "interrupted":
                if error_category == "terminal_required":
                    LOGGER.error("Paused. Run harness resume %s", run_id)
                LOGGER.error("Workflow interrupted.")
                return 130
            if status == "failed":
                LOGGER.error("Workflow failed.")
                return 1
            index += 1

        # A final normal step persists the terminal run outcome atomically
        # with its worklog record.  This branch is only for a zero-step or
        # already-complete resume, where no step outcome was written.
        if completed_steps == total:
            write_stage = "run outcome"
            finish_workflow_run(run_id, "succeeded", utc_timestamp())
    except sqlite3.Error as error:
        if isinstance(error, RunOutcomeWriteError):
            write_stage = "run outcome"
        LOGGER.error("Could not save workflow progress (%s).", write_stage)
        return 1

    LOGGER.info("Workflow complete.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a workflow.")
    add_workflow_arguments(parser)
    arguments = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        workflow = prepare_workflow(arguments.workflow_file, dict(arguments.set), verify_agents=True)
        setup()
        raise SystemExit(run_workflow(workflow, print_run_id=bool(arguments.set)))
    except OSError:
        LOGGER.error("Could not read workflow file %s.", arguments.workflow_file)
        raise SystemExit(1)
    except ValueError as error:
        LOGGER.error("%s: %s", arguments.workflow_file, error)
        raise SystemExit(1)
    except RunLockError as error:
        LOGGER.error("%s", error)
        raise SystemExit(1)
    except UnsupportedSchema as error:
        LOGGER.error("%s", error)
        raise SystemExit(1)
    except sqlite3.Error:
        LOGGER.error("Could not set up workflow history.")
        raise SystemExit(1)
    except KeyboardInterrupt:
        LOGGER.error("Workflow interrupted.")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
