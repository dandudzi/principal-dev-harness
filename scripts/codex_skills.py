"""Codex App Server skill discovery for interactive workflow steps."""

from __future__ import annotations

import json
import os
import select
import subprocess
from time import monotonic
from pathlib import Path

from workflow_step import RunContext


_TIMEOUT_SECONDS = 5


def _app_server_command(context: RunContext, config: dict[str, object]) -> list[str]:
    # Keep these option mappings aligned with interactive.codex_command.  The
    # app-server process must see the same effective Codex configuration as the
    # foreground process it authorizes.
    from interactive import codex_command_prefix

    return [*codex_command_prefix(context, config), "app-server", "--listen", "stdio://"]


def _read_response(
    process: subprocess.Popen[bytes], request_id: int, deadline: float, pending: bytes,
) -> tuple[object, bytes]:
    if process.stdout is None:
        raise ValueError("Codex cannot verify required skills")
    while True:
        if b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("Codex skill discovery returned malformed JSONL") from error
            if not isinstance(message, dict):
                raise ValueError("Codex skill discovery returned malformed JSONL")
            if message.get("id") != request_id:
                continue
            if "error" in message or "result" not in message:
                raise ValueError("Codex skill discovery request failed")
            return message["result"], pending
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("Codex skill discovery timed out")
        ready, _, _ = select.select([process.stdout.fileno()], [], [], remaining)
        if not ready:
            raise ValueError("Codex skill discovery timed out")
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:
            raise ValueError("Codex skill discovery did not return a skills list")
        pending += chunk


def _list_skills(context: RunContext, config: dict[str, object]) -> tuple[dict[str, object], ...]:
    cwd = str(Path.cwd().resolve())
    try:
        process = subprocess.Popen(
            _app_server_command(context, config),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
        )
    except OSError as error:
        raise ValueError("Codex cannot verify required skills") from error

    deadline = monotonic() + _TIMEOUT_SECONDS
    pending = b""
    try:
        if process.stdin is None:
            raise ValueError("Codex cannot verify required skills")
        initialize_request = {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "principal-dev-harness", "version": "1"},
                "capabilities": {},
            },
        }
        process.stdin.write((json.dumps(initialize_request) + "\n").encode())
        process.stdin.flush()
        initialize, pending = _read_response(process, 1, deadline, pending)
        if not isinstance(initialize, dict):
            raise ValueError("Codex skill discovery returned malformed JSONL")
        process.stdin.write((json.dumps({"method": "initialized", "params": {}}) + "\n").encode())
        process.stdin.write((json.dumps({
            "id": 2,
            "method": "skills/list",
            "params": {"cwds": [cwd], "forceReload": True},
        }) + "\n").encode())
        process.stdin.flush()
        result, pending = _read_response(process, 2, deadline, pending)
    except OSError as error:
        raise ValueError("Codex cannot verify required skills") from error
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
        raise ValueError("Codex cannot verify required skills")
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise ValueError("Codex skill discovery returned malformed skills list")
    entries = [entry for entry in result["data"] if isinstance(entry, dict) and entry.get("cwd") == cwd]
    if len(entries) != 1 or not isinstance(entries[0].get("skills"), list):
        raise ValueError("Codex skill discovery returned malformed skills list")
    if entries[0].get("errors") not in (None, []):
        raise ValueError("Codex cannot verify required skills")
    skills: list[dict[str, object]] = []
    for skill in entries[0]["skills"]:
        if not isinstance(skill, dict) or not isinstance(skill.get("name"), str) or not isinstance(skill.get("enabled"), bool):
            raise ValueError("Codex skill discovery returned malformed skills list")
        skills.append(skill)
    return tuple(skills)


def ensure_available(context: RunContext, config: dict[str, object], step_name: str) -> None:
    """Require every declared interactive skill to be enabled in the launch cwd."""
    from interactive import required_skills

    required = required_skills(config)
    if not required:
        return
    try:
        enabled = {skill["name"] for skill in _list_skills(context, config) if skill["enabled"]}
    except ValueError as error:
        names = ", ".join(repr(name) for name in required)
        raise ValueError(f"step {step_name}: Codex skill {names} could not be verified: {error}") from error
    for name in required:
        if name not in enabled:
            raise ValueError(f"step {step_name}: Codex skill {name!r} is unavailable or disabled")
