from dataclasses import replace
from uuid import uuid4

from command_line_input import Step as CommandLineInputStep
from database import save_run_settings
from workflow_step import RunContext


class Step(CommandLineInputStep):
    creates_run = True

    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        if context.run_id is not None:
            raise ValueError("run settings have already been saved")

        collected = super().run(context, config)
        resolved = collected.settings.copy()
        for name, template in collected.setting_definitions.items():
            if not isinstance(template, str):
                continue
            try:
                resolved[name] = template.format_map(collected.settings)
            except KeyError as error:
                raise ValueError(f"{name} references an unset setting: {error.args[0]}") from error
            except (AttributeError, IndexError, ValueError) as error:
                raise ValueError(f"{name} has an invalid settings template: {error}") from error

        run_id = str(uuid4())
        save_run_settings(run_id, resolved)
        return replace(collected, run_id=run_id, settings=resolved)
