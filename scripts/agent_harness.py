"""Agent harness operations used by workflow validation and terminal launch."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from shutil import which

import codex_skills
import opencode
from workflow_step import AgentDefinition


@dataclass(frozen=True)
class AgentLaunch:
    command: list[str]
    environment: dict[str, str] | None = None
    session_id: str | None = None


def agent_tool_name(harness: str | None) -> str:
    return {"codex": "Codex", "opencode": "OpenCode"}.get(harness, "Agent")


def validate_agent_options(agent: AgentDefinition) -> None:
    if agent.harness == "opencode":
        opencode.validate_options(agent)


def check_agent_requirements(
    agent: AgentDefinition, *, name: str, step: str, skills: tuple[str, ...], cwd: Path,
) -> opencode.EffectiveSelection | None:
    try:
        if which(agent.harness) is None:
            raise ValueError(f"{agent_tool_name(agent.harness)} is not installed or is not on PATH")
        if agent.harness == "opencode":
            return opencode.check_requirements(agent, skills, cwd)
        codex_skills.check_requirements(agent, skills, cwd)
        return None
    except ValueError as error:
        raise ValueError(f"step {step}: {error} (agent {name!r})") from error


def skill_instructions(agent: AgentDefinition, skills: tuple[str, ...]) -> tuple[str, ...]:
    if agent.harness == "opencode":
        return opencode.skill_instructions(skills)
    return tuple(f"${name}" for name in skills)


def prepare_agent_launch(
    agent: AgentDefinition, selection: opencode.EffectiveSelection | None, prompt: str, cwd: Path,
) -> AgentLaunch:
    if agent.harness == "opencode":
        assert selection is not None
        return AgentLaunch(*opencode.prepare_launch(agent, selection, prompt, cwd))
    return AgentLaunch([*codex_skills.codex_command_prefix(agent), "--", prompt])
