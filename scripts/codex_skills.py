"""Codex commands and App Server discovery for interactive steps."""

from __future__ import annotations

import json
import os
import select
import subprocess
from pathlib import Path
from time import monotonic

from workflow_step import AgentDefinition


_TIMEOUT_SECONDS = 5


def codex_command_prefix(agent: AgentDefinition) -> list[str]:
    """Build the same option list for the terminal and App Server."""
    command = ["codex"]
    if agent.model is not None:
        command.extend(("--model", agent.model))
    for key, value in (
        ("model_reasoning_effort", agent.reasoning_level),
        ("service_tier", agent.mode),
        ("approvals_reviewer", agent.approval),
    ):
        if value is not None:
            # Validated printable strings can use JSON's TOML-compatible escapes.
            command.extend(("-c", f"{key}={json.dumps(value, ensure_ascii=False)}"))
    return command


def _read_response(
    process: subprocess.Popen[bytes], request_id: int, deadline: float, pending: bytes,
) -> tuple[dict, bytes]:
    assert process.stdout is not None
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("Codex metadata request timed out")
        if b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("Codex returned malformed metadata") from error
            if not isinstance(message, dict):
                raise ValueError("Codex returned malformed metadata")
            if message.get("id") != request_id:
                continue
            if "error" in message or not isinstance(message.get("result"), dict):
                raise ValueError("Codex metadata request failed")
            return message["result"], pending
        ready, _, _ = select.select([process.stdout.fileno()], [], [], remaining)
        if not ready:
            raise ValueError("Codex metadata request timed out")
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:
            raise ValueError("Codex did not return metadata")
        pending += chunk


def _check_model(request, agent: AgentDefinition, cwd: Path) -> None:
    model = agent.model
    if model is None:
        config = request("config/read", {"cwd": str(cwd)}).get("config")
        if not isinstance(config, dict):
            raise ValueError("Codex returned malformed model settings")
        model = config.get("model")
        if model is not None and not isinstance(model, str):
            raise ValueError("Codex returned malformed model settings")

    params: dict[str, object] = {"includeHidden": model is not None}
    cursors: set[str] = set()
    while True:
        page = request("model/list", params)
        items = page.get("data")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("Codex returned a malformed model catalog")
        match = next(
            (item for item in items if (
                item.get("isDefault") is True if model is None
                else model in (item.get("id"), item.get("model"))
            )),
            None,
        )
        if match is not None:
            break
        cursor = page.get("nextCursor")
        if cursor is None:
            description = "default model" if model is None else f"model {model!r}"
            raise ValueError(f"Codex {description} is unavailable")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ValueError("Codex returned a malformed model catalog cursor")
        cursors.add(cursor)
        params["cursor"] = cursor

    if agent.reasoning_level is not None:
        options = match.get("supportedReasoningEfforts")
        if not isinstance(options, list) or not all(
            isinstance(option, dict) and isinstance(option.get("reasoningEffort"), str) for option in options
        ):
            raise ValueError("Codex returned malformed reasoning levels")
        levels = [option["reasoningEffort"] for option in options]
        if agent.reasoning_level not in levels:
            description = model if model is not None else match.get("model", "default")
            available = ", ".join(repr(level) for level in levels) or "none"
            raise ValueError(
                f"Codex model {description!r} does not offer reasoning level {agent.reasoning_level!r}. "
                f"Available levels: {available}"
            )


def _check_skills(request, required: tuple[str, ...], cwd: Path) -> None:
    result = request("skills/list", {"cwds": [str(cwd)], "forceReload": True})
    data = result.get("data")
    if not isinstance(data, list):
        raise ValueError("Codex returned a malformed skills list")
    entries = [entry for entry in data if isinstance(entry, dict) and entry.get("cwd") == str(cwd)]
    if len(entries) != 1 or not isinstance(entries[0].get("skills"), list):
        raise ValueError("Codex returned a malformed skills list")
    if entries[0].get("errors") not in (None, []):
        raise ValueError("Codex cannot verify required skills")
    enabled: set[str] = set()
    for skill in entries[0]["skills"]:
        if not isinstance(skill, dict) or not isinstance(skill.get("name"), str) or not isinstance(skill.get("enabled"), bool):
            raise ValueError("Codex returned a malformed skills list")
        if skill["enabled"]:
            enabled.add(skill["name"])
    for name in required:
        if name not in enabled:
            raise ValueError(f"Codex skill {name!r} is unavailable or disabled")


def check_requirements(agent: AgentDefinition, skills: tuple[str, ...], cwd: Path) -> None:
    """Check the selected model and required skills without starting a session."""
    command = [*codex_command_prefix(agent), "app-server", "--listen", "stdio://"]
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd,
        )
    except OSError as error:
        raise ValueError("Codex could not start metadata discovery") from error

    deadline = monotonic() + _TIMEOUT_SECONDS
    pending = b""
    request_id = 0

    def send(message: dict) -> None:
        assert process.stdin is not None
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()

    def request(method: str, params: dict) -> dict:
        nonlocal pending, request_id
        request_id += 1
        send({"id": request_id, "method": method, "params": params})
        response, pending = _read_response(process, request_id, deadline, pending)
        return response

    try:
        request("initialize", {
            "clientInfo": {"name": "principal-dev-harness", "version": "1"},
            "capabilities": {},
        })
        send({"method": "initialized", "params": {}})
        _check_model(request, agent, cwd)
        if skills:
            try:
                _check_skills(request, skills, cwd)
            except ValueError as error:
                names = ", ".join(repr(name) for name in skills)
                if str(error).startswith("Codex skill "):
                    raise
                raise ValueError(f"Codex skills {names} could not be verified. {error}") from error
    except OSError as error:
        raise ValueError("Codex could not read agent metadata") from error
    finally:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=max(deadline - monotonic(), 0.01))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
    if process.returncode != 0:
        raise ValueError("Codex could not verify agent metadata")
