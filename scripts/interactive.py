"""Built-in interactive workflow step."""

from __future__ import annotations

import sys
import json
import os
import re
from collections.abc import Set
from dataclasses import dataclass
from pathlib import Path

from agent_harness import skill_instructions
from codex_skills import codex_command_prefix as codex_arguments
from runtime import starter_resource
from workflow_step import AgentDefinition, InteractiveHandoff, RunContext, StepError, WorkflowStep
from workflow_io import (
    WorkflowItem,
    check_items_available,
    compile_step_items,
    item_description,
    resolved_item_path,
)


@dataclass(frozen=True)
class InteractiveFile:
    output: Path
    template: Path | None


def required_skills(config: dict[str, object]) -> tuple[str, ...]:
    """Validate and return the exact skill names needed by a step."""
    declared = config.get("skills", [])
    if not isinstance(declared, list):
        raise StepError("invalid_interactive_skills")
    skills: list[str] = []
    for name in declared:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            raise StepError("invalid_interactive_skills")
        if name in skills:
            raise StepError("invalid_interactive_skills")
        skills.append(name)
    return tuple(skills)


def has_foreground_terminal() -> bool:
    """Return true only when the harness can use the current terminal."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except OSError:
        return False


def _relative_file(value: object, field: str, *, allow_parent: bool = False) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise StepError("invalid_interactive_output", field)
    path = Path(value)
    if path.is_absolute() or path == Path(".") or (not allow_parent and ".." in path.parts):
        raise StepError("invalid_interactive_output", field)
    return path


def _workflow_directory(context: RunContext) -> Path:
    if context.workflow_path is None:
        return Path.cwd()
    return context.workflow_path.parent


def configured_files(context: RunContext, config: dict[str, object]) -> tuple[InteractiveFile, ...]:
    declarations = config.get("output")
    if not isinstance(declarations, list) or not declarations:
        raise StepError("invalid_interactive_output", "output")
    files: list[InteractiveFile] = []
    names: set[Path] = set()
    for declaration in declarations:
        if not isinstance(declaration, dict) or set(declaration) != {"file"}:
            raise StepError("invalid_interactive_output", "output")
        file_config = declaration["file"]
        if not isinstance(file_config, dict) or set(file_config) not in (
            {"name"}, {"name", "template"}, {"name", "template_resource"},
        ):
            raise StepError("invalid_interactive_output", "output")
        output = _relative_file(file_config["name"], "output")
        template_value = file_config.get("template")
        template = _relative_file(template_value, "template", allow_parent=True) if template_value is not None else None
        if output in names:
            raise StepError("invalid_interactive_output", "output")
        names.add(output)
        template_path = None
        if template is not None:
            template_path = (_workflow_directory(context) / template).resolve()
        if "template_resource" in file_config:
            name = file_config["template_resource"]
            if name not in ("articulated_problem.md.template", "problem_definition.md.template"):
                raise StepError("invalid_interactive_output", "template_resource")
            # Keep workflow files created by the earlier starter valid.
            template_path = starter_resource("articulated_problem.md.template")
        if template_path is not None and not template_path.is_file():
            raise StepError("interactive_template_missing", "template")
        files.append(InteractiveFile(output, template_path))
    return tuple(files)


def resolve_run_directory(context: RunContext) -> Path:
    directory = context.settings.get("dir")
    if not isinstance(directory, str) or not directory.strip():
        raise StepError("invalid_run_directory", "dir")
    try:
        run_directory = (_workflow_directory(context) / directory).resolve()
    except OSError as error:
        raise StepError("invalid_run_directory", "dir") from error
    return run_directory


def resolved_output_paths(context: RunContext, config: dict[str, object]) -> tuple[InteractiveFile, ...]:
    run_directory = resolve_run_directory(context)
    files = configured_files(context, config)
    try:
        run_directory.mkdir(parents=True, exist_ok=True)
        run_directory = run_directory.resolve()
    except OSError as error:
        raise StepError("invalid_run_directory", "dir") from error
    resolved: list[InteractiveFile] = []
    for configured in files:
        try:
            output = (run_directory / configured.output).resolve()
            output.relative_to(run_directory)
        except (OSError, ValueError) as error:
            raise StepError("interactive_output_outside_run_directory", "output") from error
        resolved.append(InteractiveFile(output, configured.template))
    return tuple(resolved)


def resolve_interactive_agent(context: RunContext, config: dict[str, object]) -> AgentDefinition:
    """Resolve the agent definition for a built-in interactive step."""
    for option in ("model", "reasoning-level", "mode", "approval"):
        if option in config:
            raise StepError("invalid_interactive_agent_option", option)

    if context.agent_definitions is None:
        if config.get("harness") != "codex":
            raise StepError("invalid_interactive_harness", "harness")
        if config.get("agent", "default") != "default":
            raise StepError("invalid_interactive_agent", "agent")
        return AgentDefinition("codex")

    if "harness" in config:
        raise StepError("invalid_interactive_agent_option", "harness")
    name = config.get("agent")
    if not isinstance(name, str) or not name.strip():
        raise StepError("missing_interactive_agent", "agent")
    definition = context.agent_definitions.get(name)
    if definition is None:
        raise StepError("unknown_interactive_agent", "agent")
    return definition


def interactive_agent_harness(context: RunContext, config: dict[str, object]) -> str:
    if "script_path" in config:
        return "codex"
    return resolve_interactive_agent(context, config).harness


def codex_command(
    context: RunContext,
    config: dict[str, object],
    *,
    accepted_missing: Set[tuple[str, str]] = frozenset(),
) -> list[str]:
    """Build a Codex command with the shared interactive prompt."""
    agent = resolve_interactive_agent(context, config)
    if agent.harness != "codex":
        raise StepError("invalid_interactive_harness", "harness")
    prompt = interactive_prompt(context, config, agent, required_skills(config), accepted_missing=accepted_missing)
    return [*codex_arguments(agent), "--", prompt]


def interactive_prompt(
    context: RunContext,
    config: dict[str, object],
    agent: AgentDefinition,
    skills: tuple[str, ...],
    *,
    accepted_missing: Set[tuple[str, str]] = frozenset(),
) -> str:
    """Build the agent prompt after resolving every declared file."""
    prompt = config.get("initial_prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise StepError("invalid_interactive_prompt", "initial_prompt")
    files = resolved_output_paths(context, config)
    inputs = compile_step_items(config, "input")
    available = set(check_items_available(context, inputs))
    instructions = list(skill_instructions(agent, skills))
    instructions.append(prompt)
    for item in inputs:
        path = resolved_item_path(context, item)
        if item in available:
            instructions.append(f"Input file: {json.dumps(str(path))}")
        elif (item.type, item.key) in accepted_missing:
            instructions.append(
                f"Accepted missing input: {item_description(item)}. "
                "It is unavailable; proceed without it."
            )
    for configured in files:
        if configured.template is not None:
            instructions.append(f"Template file: {json.dumps(str(configured.template))}")
        instructions.append(f"Write output file: {json.dumps(str(configured.output))}")
    return "\n".join(instructions)


class Step(WorkflowStep):
    """Prepare a durable handoff for a foreground agent process."""

    yields_terminal = True

    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        resolve_interactive_agent(context, config)
        prompt = config.get("initial_prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise StepError("invalid_interactive_prompt", "initial_prompt")
        required_skills(config)
        try:
            compile_step_items(config, "input")
        except ValueError as error:
            raise StepError("invalid_interactive_output", "input") from error
        configured_files(context, config)

    def run(self, context: RunContext, config: dict[str, object]) -> InteractiveHandoff:
        if not has_foreground_terminal():
            raise StepError("terminal_required")
        resolved_output_paths(context, config)
        return InteractiveHandoff(context)
