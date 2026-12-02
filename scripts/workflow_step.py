from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RunContext:
    cli_inputs: dict[str, str]
    setting_definitions: dict[str, object]
    settings: dict[str, str] = field(default_factory=dict)
    run_id: str | None = None


class WorkflowStep(ABC):
    creates_run = False

    @abstractmethod
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        """Check configuration and inputs before the workflow runs."""

    @abstractmethod
    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        """Run the step and return the context for the next step."""
