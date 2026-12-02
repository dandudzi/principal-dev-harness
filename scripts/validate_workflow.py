import argparse
import inspect
import sys
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import yaml

from parse_workflow import parse_workflow
from workflow_step import RunContext, WorkflowStep


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class ConfiguredStep:
    name: str
    config: dict[str, object]
    script: WorkflowStep


def script_path(config: dict[str, object]) -> Path:
    value = config.get("script_path")
    if not isinstance(value, str) or not value.strip() or Path(value).is_absolute():
        raise ValueError("script_path must be a Python file path relative to the repository root")
    path = (PROJECT_ROOT / value).resolve()
    if not path.is_relative_to(PROJECT_ROOT) or path.suffix != ".py" or not path.is_file():
        raise ValueError(f"script_path does not point to a Python file in the repository: {value}")
    return path


def load_step(path: Path) -> WorkflowStep:
    module_name = f"_workflow_step_{path.stem}_{abs(hash(path))}"
    spec = spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load script {path}")
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except (Exception, SystemExit):
        del sys.modules[module_name]
        raise

    step_type = getattr(module, "Step", None)
    if not isinstance(step_type, type) or not issubclass(step_type, WorkflowStep):
        raise ValueError("script must export a concrete Step subclass of WorkflowStep")
    try:
        step = step_type()
    except TypeError as error:
        raise ValueError(f"Step must be a concrete class that takes no arguments: {error}") from error

    for method_name in ("validate", "run"):
        method = getattr(step, method_name)
        try:
            inspect.signature(method).bind(None, None)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Step.{method_name} must accept context and config") from error
        if (
            inspect.iscoroutinefunction(method)
            or inspect.isasyncgenfunction(method)
            or inspect.isgeneratorfunction(method)
        ):
            raise ValueError(f"Step.{method_name} must be a regular function")
    return step


def validate_workflow(
    path: Path, cli_inputs: dict[str, str]
) -> tuple[RunContext, list[ConfiguredStep]]:
    workflow = parse_workflow(path)
    context = RunContext(cli_inputs=cli_inputs, setting_definitions=workflow["settings"])
    steps = []
    input_names = set()
    settings_step = None

    for reference in workflow["steps"]:
        name = reference[1:]
        config = workflow.get(name)
        if not isinstance(config, dict):
            raise ValueError(f"step {name}: definition must be a mapping")
        step_type = config.get("type")
        if not isinstance(step_type, str) or not step_type.strip():
            raise ValueError(f"step {name}: type must be a nonempty string")

        try:
            step = load_step(script_path(config))
            step.validate(context, config)
        except (Exception, SystemExit) as error:
            raise ValueError(f"step {name}: {error}") from error

        if step_type == "command_line_input":
            names = config.get("input")
            if isinstance(names, list):
                input_names.update(name for name in names if isinstance(name, str))
        if step.creates_run:
            if settings_step is not None:
                raise ValueError(f"step {name}: run settings are already configured in step {settings_step}")
            settings_step = name
        steps.append(ConfiguredStep(name, config, step))

    unknown = cli_inputs.keys() - input_names
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    return context, steps


def parse_setting(argument: str) -> tuple[str, str]:
    name, separator, value = argument.partition("=")
    if not name or not separator:
        raise argparse.ArgumentTypeError("use NAME=VALUE")
    return name, value


def add_workflow_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "workflow_file", nargs="?", type=Path, default=Path("workflow.yml"),
        help="Path to the workflow file (default: workflow.yml in the current directory).",
    )
    parser.add_argument(
        "--set", action="append", type=parse_setting, default=[], metavar="NAME=VALUE",
        help="Set a workflow input. Repeat for each input.",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate a workflow YAML file.")
    add_workflow_arguments(parser)
    arguments = parser.parse_args()
    try:
        validate_workflow(arguments.workflow_file, dict(arguments.set))
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.exit(1, f"{arguments.workflow_file}: {error}\n")


if __name__ == "__main__":
    main()
