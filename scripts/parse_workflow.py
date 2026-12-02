import argparse
import json
import re
from pathlib import Path

import yaml


def parse_workflow(path: str | Path) -> dict:
    with Path(path).open(encoding="utf-8") as workflow_file:
        workflow = yaml.safe_load(workflow_file)

    if not isinstance(workflow, dict):
        raise ValueError("a workflow must be a YAML mapping")

    if "settings" not in workflow:
        raise ValueError("missing settings")
    if not isinstance(workflow["settings"], dict):
        raise ValueError("settings must be a mapping")

    steps = workflow.get("steps")
    if not isinstance(steps, list):
        raise ValueError("steps must be a list")
    for index, reference in enumerate(steps, start=1):
        if not isinstance(reference, str) or not re.fullmatch(r"\$[^\s$]+", reference):
            raise ValueError(f"steps entry {index} must be a $name reference, got {reference!r}")

    return workflow


def main() -> None:
    parser = argparse.ArgumentParser(description="Read a workflow YAML file.")
    parser.add_argument("workflow_file", type=Path, help="Path to the workflow YAML file")
    arguments = parser.parse_args()

    try:
        workflow = parse_workflow(arguments.workflow_file)
        output = json.dumps(workflow)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.exit(1, f"{arguments.workflow_file}: {error}\n")

    print(output)


if __name__ == "__main__":
    main()
