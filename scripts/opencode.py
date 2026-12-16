"""OpenCode adapter for interactive workflow steps.

The adapter keeps OpenCode-specific protocol details outside the shared agent
harness.  Metadata requests use the local OpenCode service selected by the
normal CLI resolver; they never create a session or submit a prompt.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


REQUEST_TIMEOUT_SECONDS = 15
READINESS_POLL_SECONDS = 0.1
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9_-]+")
_JSON_STRING = r'"(?:\\.|[^"\\])*"'
_JSONC_COMMENT = re.compile(rf'({_JSON_STRING})|//[^\r\n]*|/\*[\s\S]*?\*/')
_JSONC_TRAILING_COMMA = re.compile(rf'({_JSON_STRING})|,(?=\s*[}}\]])')


class AgentOptions(Protocol):
    """The OpenCode-relevant fields of a shared agent definition."""

    model: str | None
    reasoning_level: str | None
    mode: str | None
    approval: str | None


@dataclass(frozen=True)
class EffectiveSelection:
    """The model reference resolved from OpenCode's effective catalog."""

    provider_id: str | None
    model_id: str | None
    variant: str | None = None
    agent_id: str | None = None


@dataclass(frozen=True)
class _Configuration:
    model: EffectiveSelection | None
    default_agent: str | None


def _model_reference(value: str) -> EffectiveSelection:
    provider_id, separator, remainder = value.partition("/")
    if not separator or not provider_id or not remainder:
        raise ValueError("OpenCode model must be provider/model or provider/model#variant")
    model_id, marker, variant = remainder.partition("#")
    if not model_id or (marker and (not variant or "#" in variant)) or "#" in provider_id:
        raise ValueError("OpenCode model must be provider/model or provider/model#variant")
    return EffectiveSelection(provider_id, model_id, variant or None)


def validate_options(agent: AgentOptions) -> None:
    """Reject options that OpenCode cannot apply to a foreground session."""
    if agent.mode is not None:
        raise ValueError("OpenCode agent mode must be omitted")
    if agent.approval not in (None, "user"):
        raise ValueError("OpenCode agent approval must be user or omitted")
    if agent.model is not None:
        selection = _model_reference(agent.model)
        if selection.variant is not None and agent.reasoning_level is not None:
            raise ValueError("OpenCode model variant and reasoning level cannot both be set")


def _api(
    operation: str, cwd: Path, data: dict[str, object] | None = None, *, location: bool = True,
) -> object:
    """Call one local OpenCode API operation with bounded, safe diagnostics."""
    command = ["opencode", "api", operation]
    if location:
        command.extend(("--param", f"location[directory]={cwd}"))
    if data is not None:
        command.extend(("--data", json.dumps(data, separators=(",", ":"), ensure_ascii=False)))
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=REQUEST_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"OpenCode {operation} request failed") from error
    if result.returncode != 0:
        raise ValueError(f"OpenCode {operation} request failed")
    try:
        return json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(f"OpenCode {operation} returned malformed JSON") from error


def _data(reply: object, operation: str) -> object:
    if not isinstance(reply, dict) or "data" not in reply:
        raise ValueError(f"OpenCode {operation} returned invalid metadata")
    return reply["data"]


def _catalog(cwd: Path) -> tuple[dict[str, object], ...]:
    deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
    while True:
        result = _data(_api("model.list", cwd), "model.list")
        if result not in (None, []):
            break
        if time.monotonic() >= deadline:
            raise ValueError("OpenCode model catalog did not become ready before the deadline")
        time.sleep(min(READINESS_POLL_SECONDS, max(deadline - time.monotonic(), 0)))
    if not isinstance(result, list):
        raise ValueError("OpenCode model.list returned invalid metadata")
    catalog: list[dict[str, object]] = []
    for model in result:
        if not isinstance(model, dict):
            raise ValueError("OpenCode model.list returned invalid metadata")
        provider_id = model.get("providerID")
        model_id = model.get("id")
        if not isinstance(provider_id, str) or not isinstance(model_id, str):
            raise ValueError("OpenCode model.list returned invalid metadata")
        catalog.append(model)
    return tuple(catalog)


def _configuration(cwd: Path) -> _Configuration:
    """Read V2 configuration documents in their precedence order."""
    reply = _api("config.get", cwd)
    if not isinstance(reply, list):
        raise ValueError("OpenCode config.get returned invalid metadata")
    model = None
    default_agent = None
    for document in reply:
        if not isinstance(document, dict) or document.get("type") != "document":
            continue
        info = document.get("info")
        if not isinstance(info, dict):
            raise ValueError("OpenCode config.get returned invalid metadata")
        configured_model = info.get("model")
        if configured_model is not None:
            if not isinstance(configured_model, dict):
                raise ValueError("OpenCode config.get returned invalid metadata")
            provider_id = configured_model.get("providerID")
            model_id = configured_model.get("model", configured_model.get("id"))
            variant = configured_model.get("variant")
            if (
                not isinstance(provider_id, str)
                or not isinstance(model_id, str)
                or (variant is not None and not isinstance(variant, str))
            ):
                raise ValueError("OpenCode config.get returned invalid metadata")
            model = EffectiveSelection(provider_id, model_id, variant)
        configured_agent = info.get("default_agent")
        if configured_agent is not None:
            if not isinstance(configured_agent, str) or not configured_agent:
                raise ValueError("OpenCode config.get returned invalid metadata")
            default_agent = configured_agent
    return _Configuration(model, default_agent)


def _configured_default(cwd: Path, configuration: _Configuration) -> EffectiveSelection | None:
    result = _data(_api("model.default", cwd), "model.default")
    if result is None:
        return configuration.model
    if not isinstance(result, dict):
        raise ValueError("OpenCode model.default returned invalid metadata")
    provider_id = result.get("providerID")
    model_id = result.get("id")
    variant = result.get("variant")
    if (
        not isinstance(provider_id, str)
        or not isinstance(model_id, str)
        or (variant is not None and not isinstance(variant, str))
    ):
        raise ValueError("OpenCode model.default returned invalid metadata")
    return EffectiveSelection(provider_id, model_id, variant)


def _find_model(
    catalog: tuple[dict[str, object], ...], selection: EffectiveSelection,
) -> dict[str, object]:
    for model in catalog:
        if model["providerID"] == selection.provider_id and model["id"] == selection.model_id:
            return model
    raise ValueError(
        f"OpenCode model {selection.provider_id}/{selection.model_id!s} is unavailable"
    )


def _variant_ids(model: dict[str, object]) -> tuple[str, ...]:
    variants = model.get("variants", [])
    if not isinstance(variants, list):
        raise ValueError("OpenCode model.list returned invalid metadata")
    names: list[str] = []
    for variant in variants:
        name = variant if isinstance(variant, str) else variant.get("id") if isinstance(variant, dict) else None
        if not isinstance(name, str):
            raise ValueError("OpenCode model.list returned invalid metadata")
        names.append(name)
    return tuple(names)


def _check_variant(model: dict[str, object], selection: EffectiveSelection) -> None:
    if selection.variant is None:
        return
    available = _variant_ids(model)
    if selection.variant not in available:
        levels = ", ".join(sorted(available)) or "none"
        raise ValueError(
            f"OpenCode reasoning level {selection.variant!r} is unavailable; available levels: {levels}"
        )


def _permissions_deny_skill(permissions: object, skill: str) -> bool:
    """Read V2 permission rules without changing OpenCode's configured rules."""
    if not isinstance(permissions, list):
        raise ValueError("OpenCode agent.list returned invalid permissions")
    effect = None
    for rule in permissions:
        if not isinstance(rule, dict):
            raise ValueError("OpenCode agent.list returned invalid permissions")
        action = rule.get("action")
        resource = rule.get("resource")
        candidate = rule.get("effect")
        if not all(isinstance(value, str) for value in (action, resource, candidate)):
            raise ValueError("OpenCode agent.list returned invalid permissions")
        if not _matches(action, "skill") or not _matches(resource, skill):
            continue
        # The V2 policy uses the last matching action/resource rule.
        effect = candidate
    return effect == "deny"


def _matches(pattern: str, value: str) -> bool:
    """Match an OpenCode V2 whole-resource glob without shell expansion."""
    expression = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(expression, value) is not None


def _default_agent(cwd: Path, configured: str | None) -> tuple[str, object]:
    result = _data(_api("agent.list", cwd), "agent.list")
    if not isinstance(result, list):
        raise ValueError("OpenCode agent.list returned invalid metadata")
    agents: list[dict[str, object]] = []
    for agent in result:
        if not isinstance(agent, dict):
            raise ValueError("OpenCode agent.list returned invalid metadata")
        agent_id = agent.get("id")
        mode = agent.get("mode")
        hidden = agent.get("hidden")
        if (
            not isinstance(agent_id, str)
            or not agent_id
            or not agent_id.isprintable()
            or any(character.isspace() for character in agent_id)
            or not isinstance(mode, str)
            or not isinstance(hidden, bool)
        ):
            raise ValueError("OpenCode agent.list returned invalid metadata")
        agents.append(agent)

    def selectable(agent: dict[str, object] | None) -> bool:
        return agent is not None and agent["mode"] in ("primary", "all") and not agent["hidden"]

    by_id = {agent["id"]: agent for agent in agents}
    selected = by_id.get(configured) if configured is not None else None
    if not selectable(selected):
        selected = by_id.get("build")
    if not selectable(selected):
        selected = next((agent for agent in agents if selectable(agent)), None)
    if selected is None:
        raise ValueError("OpenCode agent.list returned no selectable default agent")
    return selected["id"], selected.get("permissions", selected.get("permission"))


def _check_skills(skills: tuple[str, ...], permissions: object, cwd: Path) -> None:
    result = _data(_api("skill.list", cwd), "skill.list")
    if not isinstance(result, list):
        raise ValueError("OpenCode skill.list returned invalid metadata")
    names = {
        entry.get("id", entry.get("name"))
        for entry in result
        if isinstance(entry, dict) and isinstance(entry.get("id", entry.get("name")), str)
    }
    if len(names) != len(result):
        raise ValueError("OpenCode skill.list returned invalid metadata")
    for skill in skills:
        if skill not in names:
            raise ValueError(f"OpenCode skill {skill!r} is unavailable")
        if _permissions_deny_skill(permissions, skill):
            raise ValueError(f"OpenCode skill {skill!r} is denied by the effective agent permissions")


def check_requirements(
    agent: AgentOptions, skills: tuple[str, ...], cwd: Path,
) -> EffectiveSelection:
    """Resolve and verify all OpenCode requirements without creating a session."""
    validate_options(agent)
    if agent.approval == "user":
        _prompt_environment()
    directory = Path(cwd).resolve()
    configuration = _configuration(directory)
    catalog = _catalog(directory)
    selection = _model_reference(agent.model) if agent.model is not None else _configured_default(directory, configuration)
    native_agent, permissions = _default_agent(directory, configuration.default_agent)
    if selection is None:
        if agent.reasoning_level is not None:
            raise ValueError("OpenCode cannot validate a reasoning level without a default model")
        effective = EffectiveSelection(None, None, None, native_agent)
    else:
        model = _find_model(catalog, selection)
        effective = EffectiveSelection(
            selection.provider_id, selection.model_id, agent.reasoning_level or selection.variant, native_agent,
        )
        _check_variant(model, effective)
    required = tuple(skills)
    if required:
        _check_skills(required, permissions, directory)
    return effective


def skill_instructions(skills: tuple[str, ...]) -> tuple[str, ...]:
    """Return the skill references included in the initial OpenCode prompt."""
    return tuple(f"Use the skill tool to load the {skill} skill before proceeding." for skill in skills)


def _read_inline_config(configured: str) -> object:
    # OpenCode accepts comments and trailing commas in inline settings.
    without_comments = _JSONC_COMMENT.sub(lambda match: match[1] or " ", configured)

    def remove_trailing_comma(match: re.Match[str]) -> str:
        if match[1] is not None:
            return match[1]
        if without_comments[:match.start()].rstrip().endswith(("{", "[", ",")):
            return ","
        return ""

    return json.loads(_JSONC_TRAILING_COMMA.sub(remove_trailing_comma, without_comments))


def _prompt_environment() -> dict[str, str]:
    configured = os.environ.get("OPENCODE_CLI_CONFIG_CONTENT")
    if configured is None:
        content: dict[str, object] = {}
    else:
        try:
            content = _read_inline_config(configured)
        except json.JSONDecodeError as error:
            raise ValueError("OpenCode inline configuration is not valid JSON or JSONC") from error
        if not isinstance(content, dict):
            raise ValueError("OpenCode inline configuration must be a JSON object")
    session = content.get("session", {})
    if not isinstance(session, dict):
        raise ValueError("OpenCode inline session configuration must be a JSON object")
    content["session"] = {**session, "permissions": "prompt"}
    try:
        encoded = json.dumps(content, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except ValueError as error:
        raise ValueError("OpenCode inline configuration must use finite numbers") from error
    return {"OPENCODE_CLI_CONFIG_CONTENT": encoded}


def prepare_launch(
    agent: AgentOptions, selection: EffectiveSelection, prompt: str, cwd: Path,
) -> tuple[list[str], dict[str, str] | None, str]:
    """Create one fresh native session and prepare its full-screen client command."""
    validate_options(agent)
    environment = _prompt_environment() if agent.approval == "user" else None
    directory = Path(cwd).resolve()
    payload: dict[str, object] = {
        "location": {"directory": str(directory)},
    }
    if (selection.provider_id is None) != (selection.model_id is None):
        raise ValueError("OpenCode model selection is incomplete")
    if selection.provider_id is not None and selection.model_id is not None:
        model: dict[str, str] = {"providerID": selection.provider_id, "id": selection.model_id}
        if selection.variant is not None:
            model["variant"] = selection.variant
        payload["model"] = model
    if selection.agent_id is not None:
        payload["agent"] = selection.agent_id
    reply = _data(_api("session.create", directory, payload, location=False), "session.create")
    if not isinstance(reply, dict) or not isinstance(reply.get("id"), str) or not _SESSION_ID.fullmatch(reply["id"]):
        raise ValueError("OpenCode session.create returned invalid metadata")
    session_id = reply["id"]
    return ["opencode", "--session", session_id, "--prompt", prompt], environment, session_id
