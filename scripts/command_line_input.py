from dataclasses import replace

from workflow_step import RunContext, StepError, WorkflowStep


def validated_input_types(context: RunContext, config: dict[str, object]) -> dict[str, str]:
    names = config.get("input")
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise StepError("invalid_input_list")
    types = {}
    for name in names:
        if name in types:
            raise StepError("repeated_input", name)
        declaration = context.setting_definitions.get(name)
        kind = declaration.get("type") if isinstance(declaration, dict) else None
        if kind not in ("mandatory", "optional"):
            raise StepError("invalid_input", name)
        if context.cli_inputs and kind == "mandatory" and not context.cli_inputs.get(name, "").strip():
            raise StepError("input_required", name)
        types[name] = kind
    return types


class Step(WorkflowStep):
    def validate(self, context: RunContext, config: dict[str, object]) -> None:
        validated_input_types(context, config)

    def run(self, context: RunContext, config: dict[str, object]) -> RunContext:
        types = validated_input_types(context, config)
        settings = context.settings.copy()
        provided = []
        for name, kind in types.items():
            if context.cli_inputs:
                value = context.cli_inputs.get(name, "")
            else:
                try:
                    value = input(f"{name} ({kind}): ")
                except EOFError as error:
                    raise StepError("input_ended", name) from error
            if value.strip():
                settings[name] = value
                provided.append(name)
            elif kind == "mandatory":
                raise StepError("input_required", name)

        if context.observation is not None:
            context.observation.record_input("source", "arguments" if context.cli_inputs else "prompt")
            context.observation.record_input("provided_fields", provided)
            context.observation.record_output("collected_fields", provided)
        return replace(context, settings=settings)
