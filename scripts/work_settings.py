from dataclasses import replace

from command_line_input import Step as CommandLineInputStep
from command_line_input import record_saved_settings, resolve_setting
from workflow_step import RunContext, StepError


class Step(CommandLineInputStep):
    """Support workflow files that explicitly name this earlier handler."""

    saves_run_settings = True

    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        run_id = context.run_id
        if run_id is None:
            raise StepError("missing_run_id")

        collected = super().run(context, config)
        resolved = collected.settings.copy()
        for name, template in collected.setting_definitions.items():
            if not isinstance(template, str):
                continue
            resolved[name] = resolve_setting(name, template, collected.settings)

        record_saved_settings(collected, run_id)
        return replace(collected, settings=resolved)
