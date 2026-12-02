import json
import sqlite3
from contextlib import closing
from pathlib import Path


DATABASE_PATH = Path(__file__).resolve().parents[1] / "db.sqlite3"
MIGRATIONS_PATH = Path(__file__).resolve().parent / "migrations"


def apply_migrations() -> None:
    migrations = sorted(MIGRATIONS_PATH.glob("[0-9][0-9][0-9][0-9]_migration.sql"))
    with closing(sqlite3.connect(DATABASE_PATH, autocommit=True)) as database:
        database.execute("PRAGMA foreign_keys = ON")
        # Read the version under the write lock so concurrent setup runs serialize.
        database.execute("BEGIN IMMEDIATE")
        (applied_version,) = database.execute("PRAGMA user_version").fetchone()

        for migration in migrations:
            version = int(migration.name[:4])
            if version <= applied_version:
                continue

            try:
                database.executescript(migration.read_text(encoding="utf-8"))
            except sqlite3.Error as error:
                error.add_note(f"Migration failed: {migration.name}")
                raise
            database.execute(f"PRAGMA user_version = {version}")

        database.execute("COMMIT")


def save_run_settings(run_id: str, settings: dict[str, str]) -> None:
    with closing(sqlite3.connect(DATABASE_PATH, autocommit=True)) as database:
        database.execute(
            "INSERT INTO run_settings (run_id, settings) VALUES (?, ?)",
            (run_id, json.dumps(settings)),
        )


if __name__ == "__main__":
    apply_migrations()
