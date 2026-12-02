# Architecture rules

- Make every database schema change through a migration file.
- Validate inputs at the start of each script. Stop immediately if validation fails.
- Use a generic script class for each step type. Use a step-specific script only when the generic class cannot meet the step's requirements. The generic `command_line_input` class collects the user inputs declared for the step in the workflow YAML.
- Use the `event` table only for workflow messages that scripts and steps exchange, such as commands, domain events, and integration events. Store observability records separately.
