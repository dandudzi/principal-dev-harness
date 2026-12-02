CREATE TABLE run_settings (
    run_id TEXT PRIMARY KEY NOT NULL,
    settings TEXT NOT NULL CHECK (json_valid(settings) AND json_type(settings) = 'object')
);
