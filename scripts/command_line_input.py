from dataclasses import replace

from workflow_step import RunContext, WorkflowStep


def validated_input_types(context: RunContext, config: dict[str, object]) -> dict[str, str]:
    names = config.get("input")
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise ValueError("input must be a list of setting names")
    types = {}
    for name in names:
        if name in types:
            raise ValueError(f"input lists {name} more than once")
        declaration = context.setting_definitions.get(name)
        kind = declaration.get("type") if isinstance(declaration, dict) else None
        if kind not in ("mandatory", "optional"):
            raise ValueError(f"{name} must be declared mandatory or optional in settings")
        if context.cli_inputs and kind == "mandatory" and not context.cli_inputs.get(name, "").strip():
            raise ValueError(f"{name} is required")
        types[name] = kind
    return types


class Step(WorkflowStep):
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        validated_input_types(context, config)

    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        types = validated_input_types(context, config)
        settings = context.settings.copy()
        for name, kind in types.items():
            if context.cli_inputs:
                value = context.cli_inputs.get(name, "")
            else:
                try:
                    value = input(f"{name} ({kind}): ")
                except EOFError as error:
                    raise ValueError(f"input ended while reading {name}") from error
            if value.strip():
                settings[name] = value
            elif kind == "mandatory":
                raise ValueError(f"{name} is required")

        return replace(context, settings=settings)
