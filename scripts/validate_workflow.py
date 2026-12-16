import argparse
import hashlib
import inspect
import sys
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from string import Formatter

from agent_harness import check_agent_requirements, validate_agent_options
from command_line_input import BuiltInStep as CommandLineInputStep, resolve_setting
from parse_workflow import parse_workflow_document
from workflow_io import WorkflowItem, compile_step_items, validate_declared_inputs
from workflow_step import AgentDefinition, RunContext, StepError, WorkflowStep


@dataclass(frozen=True)
class ConfiguredStep:
    name: str
    config: dict[str, object]
    script: WorkflowStep
    inputs: tuple[WorkflowItem, ...]
    outputs: tuple[WorkflowItem, ...]


@dataclass(frozen=True)
class ValidatedWorkflow:
    config_path: Path
    config_hash: str
    context: RunContext
    steps: list[ConfiguredStep]


class StepConfigurationError(ValueError):
    pass


_AGENT_FIELDS = {"name", "harness", "model", "reasoning-level", "mode", "approval"}


def _agent_string(value: object, field: str, *, model: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value
        or any(character.isspace() or not character.isprintable() for character in value)
    ):
        raise ValueError(f"{field} must be a nonempty string without whitespace or control characters")
    if model and value.startswith("-"):
        raise ValueError(f"{field} must not start with -")
    return value


def agent_definitions(value: list[object]) -> dict[str, AgentDefinition]:
    """Validate the shared definitions and return them by their declared name."""
    definitions: dict[str, AgentDefinition] = {}
    for index, entry in enumerate(value):
        field = f"settings.agents[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"agent"}:
            raise ValueError(f"{field} must contain one agent mapping")
        configuration = entry["agent"]
        if not isinstance(configuration, dict) or not set(configuration) <= _AGENT_FIELDS:
            raise ValueError(f"{field}.agent must be a valid agent mapping")

        name = configuration.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{field}.agent.name must be a nonempty string")
        if name in definitions:
            raise ValueError(f"{field}.agent.name must be unique")

        harness = configuration.get("harness")
        if harness not in ("codex", "opencode"):
            raise ValueError(f"{field}.agent.harness must be codex or opencode")

        model = None
        if "model" in configuration:
            model = _agent_string(configuration["model"], f"{field}.agent.model", model=True)
        reasoning_level = None
        if "reasoning-level" in configuration:
            reasoning_level = _agent_string(
                configuration["reasoning-level"], f"{field}.agent.reasoning-level"
            )
        mode = configuration.get("mode")
        if "mode" in configuration and mode != "fast":
            raise ValueError(f"{field}.agent.mode must be fast")
        approval = configuration.get("approval")
        if "approval" in configuration and approval not in ("auto_review", "user"):
            raise ValueError(f"{field}.agent.approval must be auto_review or user")

        agent = AgentDefinition(
            harness=harness,
            model=model,
            reasoning_level=reasoning_level,
            mode=mode,
            approval=approval,
        )
        try:
            validate_agent_options(agent)
        except ValueError as error:
            raise ValueError(f"{field}.agent {name!r}: {error}") from error
        definitions[name] = agent
    return definitions


def workflow_context(
    settings: dict[str, object], cli_inputs: dict[str, str], workflow_path: Path,
) -> RunContext:
    """Build the context while separating shared agents from run settings."""
    definitions = settings.copy()
    declared_agents = definitions.get("agents")
    shared_agents = None
    if isinstance(declared_agents, list):
        shared_agents = agent_definitions(declared_agents)
        del definitions["agents"]
    elif "agents" in definitions and not (
        isinstance(declared_agents, str)
        or (isinstance(declared_agents, dict) and declared_agents.get("type") in ("mandatory", "optional"))
    ):
        raise ValueError("settings.agents must be a shared agent list or a mandatory or optional input")
    return RunContext(
        cli_inputs=cli_inputs,
        setting_definitions=definitions,
        agent_definitions=shared_agents,
        workflow_path=workflow_path,
    )


def script_path(config: dict[str, object], workflow_directory: Path) -> Path:
    value = config.get("script_path")
    if not isinstance(value, str) or not value.strip() or Path(value).is_absolute():
        raise StepConfigurationError(
            "script_path must be a Python file path relative to the workflow directory"
        )
    path = (workflow_directory / value).resolve()
    if not path.is_relative_to(workflow_directory) or path.suffix != ".py" or not path.is_file():
        raise StepConfigurationError("script_path does not point to a Python file in the workflow directory")
    return path


def load_step(path: Path) -> WorkflowStep:
    module_name = f"_workflow_step_{path.stem}_{abs(hash(path))}"
    spec = spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise StepConfigurationError("cannot load script")
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        # A step edited before resume can have the same size and timestamp.
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    except (Exception, SystemExit):
        del sys.modules[module_name]
        raise

    step_type = getattr(module, "Step", None)
    if not isinstance(step_type, type) or not issubclass(step_type, WorkflowStep):
        raise StepConfigurationError("script must export a concrete Step subclass of WorkflowStep")
    try:
        step = step_type()
    except TypeError as error:
        raise StepConfigurationError("Step must be a concrete class that takes no arguments") from error

    for method_name in ("validate", "run"):
        method = getattr(step, method_name)
        try:
            inspect.signature(method).bind(None, None)
        except (TypeError, ValueError) as error:
            raise StepConfigurationError(f"Step.{method_name} must accept context and config") from error
        if (
            inspect.iscoroutinefunction(method)
            or inspect.isasyncgenfunction(method)
            or inspect.isgeneratorfunction(method)
        ):
            raise StepConfigurationError(f"Step.{method_name} must be a regular function")
    return step


def configured_step(step_type: str, config: dict[str, object], workflow_directory: Path) -> WorkflowStep:
    if "script_path" in config:
        return load_step(script_path(config, workflow_directory))
    if step_type == "command_line_input":
        return CommandLineInputStep()
    if step_type == "interactive":
        from interactive import Step

        return Step()
    if step_type == "workflow_validation":
        from workflow_validation import Step

        return Step()
    raise StepConfigurationError(f"type {step_type!r} requires a script_path")


def template_fields(template: str, *, nested: bool = False) -> set[str]:
    names = set()
    for _, field, spec, _ in Formatter().parse(template):
        if field is None:
            continue
        name = field.partition(".")[0].partition("[")[0]
        if not name or name.isdecimal():
            raise ValueError("a settings template requires named inputs")
        names.add(name)
        if "{" in spec:
            if nested:
                raise ValueError("a settings template has too many nested fields")
            names.update(template_fields(spec, nested=True))
    return names


def configure_run_settings(
    context: RunContext,
    steps: list[ConfiguredStep],
    inputs: dict[str, list[int]],
) -> RunContext:
    built_in_inputs = {
        index: step.script for index, step in enumerate(steps)
        if isinstance(step.script, CommandLineInputStep)
    }
    first_interactive = next((
        index for index, step in enumerate(steps)
        if step.config["type"] == "interactive" and "script_path" not in step.config
    ), None)
    if not built_in_inputs and first_interactive is None:
        return context

    definitions = context.setting_definitions
    if any(not isinstance(name, str) or not name.strip() for name in definitions):
        raise ValueError("setting names must be nonempty strings")
    templates = {name: value for name, value in definitions.items() if isinstance(value, str)}
    if first_interactive is not None and not templates.get("dir", "").strip():
        raise ValueError(f"step {steps[first_interactive].name}: settings dir must be a nonempty string")
    if "dir" in templates and (not templates["dir"].strip() or "\0" in templates["dir"]):
        raise ValueError("settings dir must be a valid directory path")

    references = {}
    for name, template in templates.items():
        try:
            references[name] = template_fields(template)
        except ValueError as error:
            raise ValueError(f"settings {name}: invalid template") from error
    try:
        order = tuple(TopologicalSorter({
            name: names.intersection(templates) for name, names in references.items()
        }).static_order())
    except CycleError as error:
        raise ValueError("settings templates contain a circular reference") from error

    settings = context.settings.copy()
    dependencies: dict[str, set[str]] = {}
    for name in order:
        dependencies[name] = {
            source for field in references[name] for source in dependencies.get(field, {field})
        }
        if not dependencies[name]:
            try:
                settings[name] = resolve_setting(name, templates[name], settings)
            except StepError as error:
                raise ValueError(f"settings {name}: invalid template") from error

    if "dir" in settings and (not settings["dir"].strip() or "\0" in settings["dir"]):
        raise ValueError("settings dir must be a valid directory path")

    directory_sources = []
    for name in sorted(dependencies.get("dir", ())):
        positions = inputs.get(name, [])
        if len(positions) > 1:
            conflicts = ", ".join(f"{steps[index].name} ({index + 1})" for index in positions)
            raise ValueError(f"settings dir references {name}, which is collected by multiple steps: {conflicts}")
        if not positions or (first_interactive is not None and positions[0] >= first_interactive):
            raise ValueError(f"settings dir references {name} without an earlier input step")
        if context.cli_inputs and not context.cli_inputs.get(name, "").strip():
            raise ValueError(f"settings dir requires an input value for {name}")
        directory_sources.append(positions[0])

    directory_ready_at = max(directory_sources, default=-1)
    if directory_sources and first_interactive is not None and not any(
        step.script.saves_run_settings for step in steps[directory_ready_at:first_interactive]
    ):
        raise ValueError("settings dir requires an input step that saves run settings before interactive use")

    ordered_templates = {name: templates[name] for name in order}
    for index, step in built_in_inputs.items():
        step.templates = ordered_templates
        step.require_directory = "dir" in templates and index >= directory_ready_at
    return replace(context, settings=settings)


def validate_workflow(
    path: Path, cli_inputs: dict[str, str]
) -> tuple[RunContext, list[ConfiguredStep]]:
    validated = prepare_workflow(path, cli_inputs)
    return validated.context, validated.steps


def prepare_workflow(
    path: Path,
    cli_inputs: dict[str, str],
    *,
    expected_hash: str | None = None,
    verify_agents: bool = False,
) -> ValidatedWorkflow:
    config_path = path.resolve()
    contents, config_hash = read_workflow_file(config_path, expected_hash=expected_hash)
    workflow = parse_workflow_document(contents)
    context = workflow_context(workflow["settings"], cli_inputs, config_path)
    steps = []
    input_steps: dict[str, list[int]] = {}
    legacy_settings_step = None

    for position, reference in enumerate(workflow["steps"]):
        name = reference[1:]
        config = workflow.get(name)
        if not isinstance(config, dict):
            raise ValueError(f"step {name}: definition must be a mapping")
        step_type = config.get("type")
        if not isinstance(step_type, str) or not step_type.strip():
            raise ValueError(f"step {name}: type must be a nonempty string")
        if step_type == "workflow_validation":
            if position != 0:
                raise ValueError("workflow_validation must be the first declared step")
            if set(config) != {"type"}:
                raise ValueError("workflow_validation must use the built-in handler without configuration")

        try:
            step = configured_step(step_type, config, config_path.parent)
            step.validate(context, config)
        except StepError as error:
            _, reason = StepError.diagnostic(error, context.setting_definitions)
            raise ValueError(f"step {name}: {reason or 'script could not be validated'}") from error
        except StepConfigurationError as error:
            raise ValueError(f"step {name}: {error}") from error
        except ModuleNotFoundError as error:
            parts = (error.name or "").split(".")
            dependency = error.name if all(part.isidentifier() for part in parts) else "unknown"
            raise ValueError(f"step {name}: missing script dependency {dependency}") from error
        except (Exception, SystemExit) as error:
            raise ValueError(f"step {name}: script could not be loaded or validated") from error

        try:
            if step_type != "interactive" or "script_path" in config:
                inputs, outputs = (), ()
            else:
                inputs = compile_step_items(config, "input")
                outputs = compile_step_items(config, "output")
        except ValueError as error:
            raise ValueError(f"step {name}: {error}") from error

        names = config.get("input")
        if step_type == "command_line_input" and isinstance(names, list):
            for input_name in {item for item in names if isinstance(item, str)}:
                input_steps.setdefault(input_name, []).append(len(steps))
        if step.creates_run or (step.saves_run_settings and "script_path" in config):
            if legacy_settings_step is not None:
                raise ValueError(f"step {name}: run settings are already configured in step {legacy_settings_step}")
            legacy_settings_step = name
        steps.append(ConfiguredStep(name, config, step, inputs, outputs))

    validate_declared_inputs(steps)

    unknown = cli_inputs.keys() - input_steps.keys()
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    context = configure_run_settings(context, steps, input_steps)
    if verify_agents:
        from interactive import required_skills, resolve_interactive_agent

        cwd = Path.cwd().resolve()
        for step in steps:
            if step.config.get("type") == "interactive" and "script_path" not in step.config:
                check_agent_requirements(
                    resolve_interactive_agent(context, step.config), name=step.config.get("agent", "default"),
                    step=step.name, skills=required_skills(step.config), cwd=cwd,
                )
    return ValidatedWorkflow(config_path, config_hash, context, steps)


def read_workflow_file(path: Path, *, expected_hash: str | None = None) -> tuple[bytes, str]:
    contents = path.read_bytes()
    config_hash = hashlib.sha256(contents).hexdigest()
    if expected_hash is not None and config_hash != expected_hash:
        raise ValueError("Workflow YAML changed since the run started.")
    return contents, config_hash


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
    except (OSError, ValueError) as error:
        parser.exit(1, f"{arguments.workflow_file}: {error}\n")


if __name__ == "__main__":
    main()
