import argparse
import sqlite3

import yaml

from setup import setup
from validate_workflow import add_workflow_arguments, validate_workflow
from workflow_step import RunContext


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a workflow.")
    add_workflow_arguments(parser)
    arguments = parser.parse_args()

    try:
        context, steps = validate_workflow(arguments.workflow_file, dict(arguments.set))
        setup()
        for step in steps:
            previous_run_id = context.run_id
            try:
                context = step.script.run(context, step.config)
                if not isinstance(context, RunContext):
                    raise ValueError("Step.run must return a RunContext")
            except (Exception, SystemExit) as error:
                raise ValueError(f"step {step.name}: {error}") from error
            if previous_run_id is None and context.run_id is not None:
                message = context.run_id if arguments.set else f"Run started. Run ID {context.run_id}"
                print(message, flush=True)
    except (OSError, ValueError, sqlite3.Error, yaml.YAMLError) as error:
        parser.exit(1, f"{arguments.workflow_file}: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "\nWorkflow interrupted.\n")

    if not arguments.set and context.run_id is not None:
        print("Workflow complete.")


if __name__ == "__main__":
    main()
