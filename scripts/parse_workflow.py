import argparse
import json
import tomllib
from pathlib import Path


def parse_workflow(path: str | Path) -> list[str]:
    with Path(path).open("rb") as workflow_file:
        workflow = tomllib.load(workflow_file)

    steps = workflow.get("steps")
    if not isinstance(steps, list) or any(not isinstance(step, str) for step in steps):
        raise ValueError("steps must be an array of strings")
    return steps


def main() -> None:
    parser = argparse.ArgumentParser(description="Read step names from a workflow TOML file.")
    parser.add_argument("workflow_file", type=Path, help="Path to the workflow TOML file")
    arguments = parser.parse_args()

    try:
        steps = parse_workflow(arguments.workflow_file)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{arguments.workflow_file}: {error}\n")

    print(json.dumps(steps))


if __name__ == "__main__":
    main()
