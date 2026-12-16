"""Terminal handoff for the built-in interactive workflow step."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import chdir
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic_ns
from typing import IO

from agent_harness import agent_tool_name, check_agent_requirements, prepare_agent_launch
from database import (
    DATABASE_PATH,
    InteractiveHandoffState,
    ResumeState,
    UnsupportedSchema,
    abandon_interactive_handoff,
    claim_interactive_handoff,
    load_interactive_handoff,
    load_resume_state,
    read_accepted_items,
    record_interactive_exit,
    record_run_diagnostic,
)
from interactive import has_foreground_terminal, interactive_prompt, required_skills, resolve_interactive_agent
from main import utc_timestamp
from run_lock import RunLockError, guard_interactive_run, lock_run
from runtime import RUNTIME_DIRECTORY, require_harness_version
from validate_workflow import prepare_workflow
from workflow_recovery import unaccepted_inputs
from workflow_step import AgentDefinition, StepError


LOGGER = logging.getLogger(__name__)


class UnavailableLaunchInputs(ValueError):
    """A required input disappeared before the interactive launch."""


@dataclass(frozen=True)
class LaunchRequest:
    agent: AgentDefinition
    name: str
    step: str
    skills: tuple[str, ...]
    prompt: str


def _load_launch_request(state: ResumeState) -> LaunchRequest:
    workflow = prepare_workflow(
        Path(state.config_path), state.cli_settings, expected_hash=state.config_hash,
    )
    if state.completed_steps >= len(workflow.steps):
        raise ValueError("Workflow run has no pending step.")
    step = workflow.steps[state.completed_steps]
    if not step.script.yields_terminal:
        raise ValueError("Pending step is not interactive.")
    settings = {**workflow.context.settings, **(state.settings or {})}
    try:
        context = replace(workflow.context, settings=settings)
        if unaccepted_inputs(context, step.inputs, state.run_id):
            raise UnavailableLaunchInputs()
        agent = resolve_interactive_agent(context, step.config)
        skills = required_skills(step.config)
        prompt = interactive_prompt(
            context, step.config, agent, skills, accepted_missing=read_accepted_items(state.run_id),
        )
        return LaunchRequest(agent, step.config.get("agent", "default"), step.name, skills, prompt)
    except StepError as error:
        _, reason = error.diagnostic(workflow.context.setting_definitions)
        raise ValueError(reason or "Could not prepare the agent for the pending step.") from error


def _run_agent(
    state: ResumeState, handoff: InteractiveHandoffState, request: LaunchRequest, guard: IO[str],
) -> None:
    started = monotonic_ns()
    harness = request.agent.harness
    tool = agent_tool_name(harness)
    diagnostic = {"execution": handoff.execution, "agent_harness": harness}
    directory = Path(state.working_directory)
    error = None
    exit_code = None
    agent_pid = None
    session_id = None
    try:
        selection = check_agent_requirements(
            request.agent, name=request.name, step=request.step, skills=request.skills, cwd=directory,
        )
        launch = prepare_agent_launch(request.agent, selection, request.prompt, directory)
        session_id = launch.session_id
        if session_id is not None:
            record_run_diagnostic(
                state.run_id, "agent_session_created", "created", **diagnostic, agent_session_id=session_id,
            )
        environment = {**os.environ, **launch.environment} if launch.environment is not None else None
        with subprocess.Popen(
            launch.command, cwd=directory, env=environment, pass_fds=(guard.fileno(),),
        ) as process:
            agent_pid = process.pid
            try:
                record_run_diagnostic(
                    state.run_id, "codex_started" if harness == "codex" else "agent_started", "started", **diagnostic,
                    agent_pid=agent_pid, agent_session_id=session_id,
                )
                exit_code = process.wait()
            except BaseException:
                process.kill()
                raise
    except ValueError as failure:
        error = f"{harness}_start_failed"
        LOGGER.error("%s", failure)
        record_run_diagnostic(state.run_id, "agent_launch_blocked", str(failure), **diagnostic)
    except OSError:
        error = f"{harness}_start_failed"
    duration = monotonic_ns() - started
    record_run_diagnostic(
        state.run_id, "codex_exit" if harness == "codex" else "agent_exit", error or "observed",
        **diagnostic, agent_pid=agent_pid, agent_session_id=session_id, exit_code=exit_code,
    )
    try:
        if not record_interactive_exit(
            handoff, exit_code=exit_code, launch_error=error,
            changed_at=utc_timestamp(), duration_ns=duration,
        ):
            raise RuntimeError(f"Could not save interactive {tool} exit.")
    except (RuntimeError, sqlite3.Error):
        record_run_diagnostic(
            state.run_id, "resume_blocked", f"Could not save the {tool} result.", **diagnostic,
        )
        raise
    record_run_diagnostic(
        state.run_id, "exit_saved", "saved", **diagnostic, agent_pid=agent_pid, agent_session_id=session_id,
    )
    # A surviving child can still hold an inherited descriptor.
    try:
        fcntl.flock(guard, fcntl.LOCK_UN)
    except OSError:
        record_run_diagnostic(
            state.run_id, "resume_blocked", "Could not release the interactive workflow lock.",
            **diagnostic, lock_path=Path(guard.name),
        )
        raise


def launch_interactive(run_id: str, launch_id: str) -> int:
    if not has_foreground_terminal():
        LOGGER.error("Paused. A terminal is required. Run harness resume %s", run_id)
        return 130
    with guard_interactive_run(DATABASE_PATH, run_id) as guard:
        with lock_run(DATABASE_PATH, run_id):
            state = load_resume_state(run_id)
            if state is None or Path(state.checkout_path) != DATABASE_PATH.parent.parent:
                raise ValueError("Could not find the saved run in this checkout.")
            require_harness_version(state.harness_version)
            handoff = load_interactive_handoff(run_id)
            if (
                handoff is None or handoff.phase != "ready" or handoff.launch_id != launch_id
                or handoff.execution.step_index != state.completed_steps + 1
            ):
                raise ValueError("This interactive handoff is no longer ready.")
            try:
                with chdir(state.working_directory):
                    request = _load_launch_request(state)
            except UnavailableLaunchInputs:
                if not abandon_interactive_handoff(handoff, utc_timestamp()):
                    raise ValueError("Could not cancel the unlaunched interactive handoff.")
                request = None
            else:
                if not claim_interactive_handoff(handoff):
                    raise ValueError("Could not claim the ready interactive handoff.")
        if request is not None:
            _run_agent(state, handoff, request, guard)
    try:
        os.execv(
            sys.executable,
            [sys.executable, str(RUNTIME_DIRECTORY / "resume_workflow.py"), run_id, "--automatic"],
        )
    except OSError:
        record_run_diagnostic(
            run_id, "resume_blocked", "Could not start automatic resume.", execution=handoff.execution,
        )
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch a pending interactive workflow step.")
    parser.add_argument("run_id")
    parser.add_argument("launch_id")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        raise SystemExit(launch_interactive(arguments.run_id, arguments.launch_id))
    except RunLockError as error:
        record_run_diagnostic(
            arguments.run_id, "launch_blocked", str(error),
            launch_id=arguments.launch_id, lock_path=error.path,
        )
        parser.exit(1, f"{error}\n")
    except (UnsupportedSchema, ValueError, RuntimeError) as error:
        record_run_diagnostic(
            arguments.run_id, "launch_blocked", str(error), launch_id=arguments.launch_id,
        )
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, f"Could not continue the interactive step. Run harness resume {arguments.run_id}\n")
    except KeyboardInterrupt:
        parser.exit(130, f"Interactive step interrupted. Run harness resume {arguments.run_id}\n")


if __name__ == "__main__":
    main()
