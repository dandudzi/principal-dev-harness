"""The explicit workflow-validation step.

Static validation happens while the workflow is prepared.  This recorded step
keeps the declaration visible in run history without repeating the work.
"""

from workflow_step import RunContext, WorkflowStep


class Step(WorkflowStep):
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        if set(config) != {"type"}:
            raise ValueError("workflow_validation has no additional configuration")

    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        return context
