import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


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
        field = setting_name(self.field) or "the setting"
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
class RunContext:
    cli_inputs: dict[str, str]
    setting_definitions: dict[str, object]
    settings: dict[str, str] = field(default_factory=dict)
    run_id: str | None = None
    observation: StepObservation | None = None


class WorkflowStep(ABC):
    creates_run = False
    saves_run_settings = False

    @abstractmethod
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        """Check configuration and inputs before the workflow runs."""

    @abstractmethod
    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        """Run the step and return the context for the next step."""
