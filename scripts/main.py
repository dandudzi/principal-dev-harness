import argparse
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic_ns
from uuid import uuid4

from database import (
    RunOutcomeWriteError,
    create_workflow_run,
    finish_workflow_run,
    record_step_outcome,
    record_step_start,
)
from setup import setup
from validate_workflow import ValidatedWorkflow, add_workflow_arguments, prepare_workflow
from workflow_step import RunContext, StepError, StepObservation


LOGGER = logging.getLogger(__name__)


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat()


def run_workflow(workflow: ValidatedWorkflow, *, print_run_id: bool) -> int:
    run_id = str(uuid4())
    context = replace(workflow.context, run_id=run_id)
    total = len(workflow.steps)
    write_stage = "run start"

    try:
        create_workflow_run(
            run_id, str(workflow.config_path), workflow.config_hash, total, utc_timestamp()
        )
        LOGGER.info("Run started. Run ID %s", run_id)
        if print_run_id:
            print(run_id, flush=True)

        for index, step in enumerate(workflow.steps, start=1):
            position = f"[{index}/{total}] {step.name}"
            observation = StepObservation()
            status, error_category, detail = "succeeded", None, None
            write_stage = "step start"
            execution = record_step_start(run_id, step.name, index, utc_timestamp())

            LOGGER.info("%s started", position)
            started = monotonic_ns()
            try:
                next_context = step.script.run(replace(context, observation=observation), step.config)
                if not isinstance(next_context, RunContext) or next_context.run_id != run_id:
                    raise StepError("invalid_step_result")
                context = next_context
            except KeyboardInterrupt:
                status, error_category = "interrupted", "interrupted"
            except StepError as error:
                status = "failed"
                error_category, detail = StepError.diagnostic(error, context.setting_definitions)
            except (Exception, SystemExit):
                status, error_category = "failed", "step_failed"

            duration_ns = monotonic_ns() - started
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
            )
            message = f"{position} {status} in {duration_ns / 1_000_000_000:.3f} s"
            if error_category:
                message += f" ({error_category})"
            if detail:
                message += f": {detail}"
            LOGGER.log(logging.INFO if status == "succeeded" else logging.ERROR, "%s", message)
            if status == "interrupted":
                LOGGER.error("Workflow interrupted.")
                return 130
            if status == "failed":
                LOGGER.error("Workflow failed.")
                return 1

        if total == 0:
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
        workflow = prepare_workflow(arguments.workflow_file, dict(arguments.set))
        setup()
        raise SystemExit(run_workflow(workflow, print_run_id=bool(arguments.set)))
    except OSError:
        LOGGER.error("Could not read workflow file %s.", arguments.workflow_file)
        raise SystemExit(1)
    except ValueError as error:
        LOGGER.error("%s: %s", arguments.workflow_file, error)
        raise SystemExit(1)
    except sqlite3.Error:
        LOGGER.error("Could not set up workflow history.")
        raise SystemExit(1)
    except KeyboardInterrupt:
        LOGGER.error("Workflow interrupted.")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
