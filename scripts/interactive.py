"""Built-in interactive Codex workflow step."""

from __future__ import annotations

import sys
import json
import os
from dataclasses import dataclass
from pathlib import Path

from workflow_step import InteractiveHandoff, RunContext, StepError, WorkflowStep


@dataclass(frozen=True)
class InteractiveFile:
    output: Path
    template: Path | None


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
        if not isinstance(file_config, dict) or not {"name"} <= set(file_config) <= {"name", "template"}:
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
            if not template_path.is_file():
                raise StepError("interactive_template_missing", "template")
        files.append(InteractiveFile(output, template_path))
    return tuple(files)


def resolve_run_directory(context: RunContext) -> Path:
    directory = context.settings.get("dir")
    if not isinstance(directory, str) or not directory.strip():
        raise StepError("invalid_run_directory", "dir")
    try:
        run_directory = (Path.cwd() / directory).resolve()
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


def codex_command(context: RunContext, config: dict[str, object]) -> list[str]:
    """Build the foreground command after resolving every declared file."""
    prompt = config.get("initial_prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise StepError("invalid_interactive_prompt", "initial_prompt")
    files = resolved_output_paths(context, config)
    instructions = [prompt]
    for configured in files:
        if configured.template is not None:
            instructions.append(f"Template file: {json.dumps(str(configured.template))}")
        instructions.append(f"Write output file: {json.dumps(str(configured.output))}")
    return ["codex", "--", "\n".join(instructions)]


class Step(WorkflowStep):
    """Prepare a durable handoff for a foreground Codex process."""

    yields_terminal = True

    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        if config.get("harness") != "codex":
            raise StepError("invalid_interactive_harness", "harness")
        agent = config.get("agent", "default")
        if agent != "default":
            raise StepError("invalid_interactive_agent", "agent")
        prompt = config.get("initial_prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise StepError("invalid_interactive_prompt", "initial_prompt")
        configured_files(context, config)

    def run(self, context: RunContext, config: dict[str, object]) -> InteractiveHandoff:
        if not has_foreground_terminal():
            raise StepError("terminal_required")
        resolved_output_paths(context, config)
        return InteractiveHandoff(context)
