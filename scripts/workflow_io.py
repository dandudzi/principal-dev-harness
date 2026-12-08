"""Typed workflow input and output declarations.

The workflow contract identifies an item by its type and normalized key.  The
first supported type is ``file``.  File keys always remain below the run
directory when they are checked at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from typing import Iterable, Sequence

from workflow_step import RunContext


@dataclass(frozen=True)
class WorkflowItem:
    """One declared workflow input or output."""

    type: str
    key: str


def _normalized_file_key(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\x00" in value
        or "\\" in value
        or any(not character.isprintable() for character in value)
    ):
        raise ValueError("file name must be a normalized relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or path == PurePosixPath(".") or ".." in path.parts:
        raise ValueError("file name must be a normalized relative POSIX path")
    normalized = path.as_posix()
    if normalized in ("", "."):
        raise ValueError("file name must be a normalized relative POSIX path")
    return normalized


def compile_items(declarations: object, direction: str) -> tuple[WorkflowItem, ...]:
    """Compile one ``input`` or ``output`` declaration into typed items."""
    if direction not in ("input", "output"):
        raise ValueError("workflow item direction must be input or output")
    if not isinstance(declarations, list):
        raise ValueError(f"{direction} must be a list of typed items")

    items: list[WorkflowItem] = []
    for declaration in declarations:
        if not isinstance(declaration, dict) or set(declaration) != {"file"}:
            raise ValueError(f"{direction} must declare typed items")
        configuration = declaration["file"]
        if not isinstance(configuration, dict) or not isinstance(configuration.get("name"), str):
            raise ValueError(f"{direction} file must declare a name")
        if direction == "input" and set(configuration) != {"name"}:
            raise ValueError("input file must only declare a name")
        key = _normalized_file_key(configuration["name"])
        item = WorkflowItem("file", key)
        if item in items:
            raise ValueError(f"{direction} declares {item.type} {item.key!r} more than once")
        items.append(item)
    return tuple(items)


def compile_step_items(config: dict[str, object], direction: str) -> tuple[WorkflowItem, ...]:
    """Compile an optional item field from a step configuration."""
    if direction not in config:
        return ()
    return compile_items(config[direction], direction)


def producer_for(
    steps: Sequence[object], consumer_index: int, item: WorkflowItem,
) -> int | None:
    """Return the nearest earlier one-based producer position for an item."""
    if consumer_index < 1 or consumer_index > len(steps):
        raise ValueError("consumer index must identify a workflow step")
    for index in range(consumer_index - 2, -1, -1):
        outputs = getattr(steps[index], "outputs", ())
        if item in outputs:
            return index + 1
    return None


def validate_declared_inputs(steps: Sequence[object]) -> None:
    """Require each declared input to have a nearest strictly earlier producer."""
    for position, step in enumerate(steps, start=1):
        name = getattr(step, "name", str(position))
        for item in getattr(step, "inputs", ()):
            if producer_for(steps, position, item) is None:
                raise ValueError(
                    f"step {name}: input {item.type} {item.key!r} has no earlier producer"
                )


def _run_directory(context: RunContext) -> Path:
    configured = context.settings.get("dir")
    if not isinstance(configured, str) or not configured.strip() or "\x00" in configured:
        raise ValueError("settings dir must be a valid run directory")
    base = context.workflow_path.parent if context.workflow_path is not None else Path.cwd()
    try:
        return (base / configured).resolve()
    except OSError as error:
        raise ValueError("settings dir must be a valid run directory") from error


def resolved_item_path(context: RunContext, item: WorkflowItem) -> Path:
    """Resolve a file item safely below the configured run directory."""
    if item.type != "file":
        raise ValueError(f"unsupported workflow item type {item.type!r}")
    key = _normalized_file_key(item.key)
    if key != item.key:
        raise ValueError("file name must be a normalized relative POSIX path")
    directory = _run_directory(context)
    try:
        path = (directory / key).resolve()
        path.relative_to(directory)
    except (OSError, ValueError) as error:
        raise ValueError("workflow file item must remain in the run directory") from error
    return path


def check_items_available(
    context: RunContext, items: Iterable[WorkflowItem],
) -> tuple[WorkflowItem, ...]:
    """Return available items and reject declarations that resolve unsafely."""
    available: list[WorkflowItem] = []
    for item in items:
        path = resolved_item_path(context, item)
        try:
            status = path.stat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ValueError(f"could not check workflow item {item.type} {item.key!r}") from error
        if not S_ISREG(status.st_mode):
            raise ValueError(f"workflow item {item.type} {item.key!r} is not a regular file")
        if status.st_size > 0:
            available.append(item)
    return tuple(available)


def item_description(item: WorkflowItem) -> str:
    """Return the stable human-readable item identity."""
    return f"{item.type}: {item.key}"
