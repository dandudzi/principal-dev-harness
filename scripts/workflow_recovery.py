"""Resolve unavailable items before a step can start or complete."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from database import WORKFLOW_RETRY_LIMIT, count_workflow_retries, read_accepted_items, record_accepted_items
from interactive import has_foreground_terminal
from validate_workflow import ValidatedWorkflow
from workflow_io import WorkflowItem, check_items_available, producer_for
from workflow_step import RunContext


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ItemResolution:
    unavailable: tuple[WorkflowItem, ...]
    paused: bool = False
    retry_from_step_index: int | None = None


def unaccepted_inputs(
    context: RunContext, inputs: tuple[WorkflowItem, ...], run_id: str,
) -> tuple[WorkflowItem, ...]:
    if not inputs:
        return ()
    available = set(check_items_available(context, inputs))
    accepted = read_accepted_items(run_id)
    return tuple(
        item for item in inputs if item not in available and (item.type, item.key) not in accepted
    )


def _restart_step(
    workflow: ValidatedWorkflow,
    context: RunContext,
    step_index: int,
    direction: str,
    items: tuple[WorkflowItem, ...],
    accepted: set[tuple[str, str]],
) -> int:
    def producer(consumer_index: int, item: WorkflowItem) -> int:
        index = producer_for(workflow.steps, consumer_index, item)
        if index is None:
            raise ValueError(f"Could not find the producer for {item.type} {item.key}.")
        return index

    pending = (
        {step_index} if direction == "output" else {producer(step_index, item) for item in items}
    )
    visited: set[int] = set()
    while pending:
        index = pending.pop()
        visited.add(index)
        inputs = workflow.steps[index - 1].inputs
        available = set(check_items_available(context, inputs))
        for item in inputs:
            if item not in available and (item.type, item.key) not in accepted:
                previous = producer(index, item)
                if previous not in visited:
                    pending.add(previous)
    return min(visited)


def _choose_items(items: tuple[WorkflowItem, ...]) -> tuple[WorkflowItem, ...]:
    if len(items) == 1:
        return items
    selection = input("Items to skip (numbers or all): ").strip().lower()
    if selection == "all":
        return items
    try:
        indices = {int(value) for value in selection.replace(",", " ").split()}
    except ValueError:
        indices = set()
    if not indices or not all(1 <= index <= len(items) for index in indices):
        LOGGER.error("Enter item numbers from the list, or enter all.")
        return ()
    return tuple(item for index, item in enumerate(items, start=1) if index in indices)


def resolve_items(
    workflow: ValidatedWorkflow,
    context: RunContext,
    run_id: str,
    step_index: int,
    direction: str,
    items: tuple[WorkflowItem, ...],
) -> ItemResolution:
    if not items:
        return ItemResolution(())
    while True:
        available = set(check_items_available(context, items))
        unavailable = tuple(item for item in items if item not in available)
        if not unavailable:
            return ItemResolution(())
        accepted = read_accepted_items(run_id)
        pending = tuple(item for item in unavailable if (item.type, item.key) not in accepted)
        if not pending:
            return ItemResolution(unavailable)
        step_name = workflow.steps[step_index - 1].name
        LOGGER.warning("Unavailable %ss for step %s.", direction, step_name)
        for index, item in enumerate(pending, start=1):
            LOGGER.warning("[%s] %s %s", index, item.type, item.key)
        if not has_foreground_terminal():
            return ItemResolution(unavailable, paused=True)

        retries = count_workflow_retries(run_id, step_index, f"{direction}_unavailable")
        restart = None
        if retries >= WORKFLOW_RETRY_LIMIT:
            LOGGER.warning(
                "Retry limit reached (%s) for %s at step %s.", WORKFLOW_RETRY_LIMIT, direction, step_name,
            )
        else:
            try:
                restart = _restart_step(workflow, context, step_index, direction, pending, accepted)
            except ValueError as error:
                LOGGER.error("%s", error)
            if restart is not None:
                LOGGER.info(
                    "Retry from step %s (%s). Steps to rerun: %s.",
                    restart, workflow.steps[restart - 1].name,
                    ", ".join(step.name for step in workflow.steps[restart - 1:step_index]),
                )
        options = "[s] resume without selected items, or [p]ause"
        if restart is not None:
            options = f"[r]etry, {options}"
        try:
            choice = input(f"Choose {options}: ").strip().lower()
            if choice in {"", "p", "pause"}:
                return ItemResolution(unavailable, paused=True)
            if restart is not None and choice in {"r", "retry"}:
                return ItemResolution(unavailable, retry_from_step_index=restart)
            if choice in {"s", "skip"}:
                selected = _choose_items(pending)
                if selected:
                    record_accepted_items(
                        run_id, step_index, direction, tuple((item.type, item.key) for item in selected),
                        datetime.now(UTC).isoformat(),
                    )
            else:
                LOGGER.error("Choose one of the displayed options.")
        except (EOFError, KeyboardInterrupt):
            return ItemResolution(unavailable, paused=True)
