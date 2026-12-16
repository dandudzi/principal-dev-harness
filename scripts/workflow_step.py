import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from database import AgentSession, load_step_session, save_step_session


class StepError(ValueError):
    """A step failure reported through a fixed diagnostic and optional setting names."""

    _DIAGNOSTICS = {
        "invalid_input_list": ("invalid_input", "input must be a list of setting names"),
        "repeated_input": ("invalid_input", "input lists {field} more than once"),
        "invalid_input": ("invalid_input", "{field} must be declared mandatory or optional in settings"),
        "input_required": ("input_required", "{field} is required"),
        "input_ended": ("input_ended", "input ended while reading {field}"),
        "missing_run_id": ("missing_run_id", "Run settings require an assigned run ID."),
        "unresolved_setting": ("unresolved_setting", "{field} references an unset setting{reference}"),
        "invalid_template": ("invalid_template", "{field} has an invalid settings template"),
        "invalid_step_result": ("invalid_step_result", "The step must return the current run context."),
        "invalid_observation_field": ("invalid_observation", "An observation needs a field name."),
        "invalid_observation_value": ("invalid_observation", "An observation must use JSON values."),
        "invalid_observation_reference": ("invalid_observation", "An observation reference needs a record type and ID."),
        "invalid_interactive_harness": ("invalid_interactive_harness", "harness must be codex"),
        "invalid_interactive_agent": ("invalid_interactive_agent", "agent must be default"),
        "missing_interactive_agent": ("invalid_interactive_agent", "agent must name a declared shared agent"),
        "unknown_interactive_agent": ("invalid_interactive_agent", "agent must name a declared shared agent"),
        "invalid_interactive_agent_option": (
            "invalid_interactive_agent_option", "{field} must be declared in settings.agents",
        ),
        "invalid_interactive_prompt": ("invalid_interactive_prompt", "initial_prompt must be a nonempty string"),
        "invalid_interactive_skills": (
            "invalid_interactive_skills", "skills must be a list of unique skill names",
        ),
        "invalid_interactive_output": ("invalid_interactive_output", "output must declare one or more valid files"),
        "interactive_template_missing": ("interactive_template_missing", "template does not name an existing file"),
        "invalid_run_directory": ("invalid_run_directory", "dir must be a valid run directory"),
        "interactive_output_outside_run_directory": ("interactive_output_outside_run_directory", "output must remain in the run directory"),
        "terminal_required": ("terminal_required", "a foreground terminal is required"),
    }

    def __init__(self, reason: str, field: str | None = None, *, reference: str | None = None):
        super().__init__()
        self.reason = reason
        self.field = field
        self.reference = reference

    def diagnostic(self, setting_definitions: dict[str, object]) -> tuple[str, str | None]:
        reason = self.reason if isinstance(self.reason, str) else ""
        diagnostic = self._DIAGNOSTICS.get(reason)
        if diagnostic is None:
            return "step_failed", None

        def setting_name(name: str | None) -> str:
            if isinstance(name, str) and name in setting_definitions:
                return json.dumps(name, ensure_ascii=False)[1:-1]
            return ""

        category, template = diagnostic
        literal_interactive_fields = {"harness", "model", "reasoning-level", "mode", "approval"}
        field = setting_name(self.field) or (
            self.field if reason == "invalid_interactive_agent_option" and self.field in literal_interactive_fields
            else "the setting"
        )
        reference = setting_name(self.reference)
        return category, template.format(field=field, reference=f" {reference}" if reference else "")


@dataclass
class StepObservation:
    """Reports selected data that the step has cleared for storage and display."""

    inputs: dict[str, object] = field(default_factory=dict)
    outputs: dict[str, object] = field(default_factory=dict)

    def record_input(self, name: str, safe_value_or_reference: object) -> None:
        self._record(self.inputs, name, safe_value_or_reference)

    def record_output(self, name: str, safe_value_or_reference: object) -> None:
        self._record(self.outputs, name, safe_value_or_reference)

    @staticmethod
    def _record(fields: dict[str, object], name: str, value: object) -> None:
        if not isinstance(name, str) or not name.strip():
            raise StepError("invalid_observation_field")
        if isinstance(value, dict) and "record_type" in value:
            if set(value) != {"record_type", "id"} or not all(
                isinstance(part, str) and part.strip() and part.isprintable()
                for part in value.values()
            ):
                raise StepError("invalid_observation_reference")
        try:
            fields[name] = json.loads(json.dumps(value, allow_nan=False))
        except (TypeError, ValueError, RecursionError, OverflowError) as error:
            raise StepError("invalid_observation_value") from error


@dataclass(frozen=True)
class StepAgentSession:
    """Access the saved agent session for one run and step position."""

    run_id: str
    step_index: int

    def load(self) -> AgentSession | None:
        return load_step_session(self.run_id, self.step_index)

    def save(self, provider: str, session_id: str) -> None:
        save_step_session(self.run_id, self.step_index, provider, session_id)


@dataclass(frozen=True)
class AgentDefinition:
    """The named agent options shared by interactive workflow steps."""

    harness: str
    model: str | None = None
    reasoning_level: str | None = None
    mode: str | None = None
    approval: str | None = None


@dataclass(frozen=True)
class RunContext:
    cli_inputs: dict[str, str]
    setting_definitions: dict[str, object]
    settings: dict[str, str] = field(default_factory=dict)
    run_id: str | None = None
    observation: StepObservation | None = None
    step_index: int | None = None
    agent_session: StepAgentSession | None = None
    # The workflow loader sets this for built-in steps that need to resolve
    # files declared next to the YAML document.  It remains optional for old
    # external step scripts.
    workflow_path: Path | None = None
    agent_definitions: dict[str, AgentDefinition] | None = None


@dataclass(frozen=True)
class InteractiveHandoff:
    """A step result that yields the terminal to an external harness.

    The runner records the attempt and handoff before transferring the terminal.
    """

    context: RunContext


class WorkflowStep(ABC):
    creates_run = False
    saves_run_settings = False
    yields_terminal = False

    @abstractmethod
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        """Check configuration and inputs before the workflow runs."""

    @abstractmethod
    def run(self, context: RunContext, config: dict[str, object]) -> RunContext | InteractiveHandoff:
        """Run the step or yield it to the terminal launcher."""
