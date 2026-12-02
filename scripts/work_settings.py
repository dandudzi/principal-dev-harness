from dataclasses import replace

from command_line_input import Step as CommandLineInputStep
from database import save_run_settings
from workflow_step import RunContext, StepError


class Step(CommandLineInputStep):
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
            try:
                resolved[name] = template.format_map(collected.settings)
            except KeyError as error:
                raise StepError("unresolved_setting", name, reference=error.args[0]) from error
            except (AttributeError, IndexError, ValueError) as error:
                raise StepError("invalid_template", name) from error

        save_run_settings(run_id, resolved)
        if collected.observation is not None:
            collected.observation.record_output(
                "run_settings", {"record_type": "run_settings", "id": run_id}
            )
        return replace(collected, settings=resolved)
