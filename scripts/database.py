import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DATABASE_PATH = Path(__file__).resolve().parents[1] / "db.sqlite3"
MIGRATIONS_PATH = Path(__file__).resolve().parent / "migrations"
TERMINAL_STEP_STATUSES = frozenset(("succeeded", "failed", "interrupted"))


@dataclass(frozen=True)
class StepExecution:
    """The committed runner start record for one configured step."""

    run_id: str
    step_id: int
    step_index: int
    step_version: str
    config_hash: str


class RunOutcomeWriteError(sqlite3.Error):
    """The atomic final workflow-run update could not be saved."""


@dataclass(frozen=True)
class RunHistory:
    """A read-only snapshot of one saved workflow run."""

    run: dict[str, Any]
    settings_saved: bool
    steps: tuple[dict[str, Any], ...]
    legacy_settings_only: bool


def apply_migrations() -> None:
    migrations = sorted(MIGRATIONS_PATH.glob("[0-9][0-9][0-9][0-9]_migration.sql"))
    with _write_transaction() as database:
        # Read the version under the write lock so concurrent setup runs serialize.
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


def save_run_settings(run_id: str, settings: dict[str, str]) -> None:
    with _write_transaction() as database:
        database.execute(
            "INSERT INTO run_settings (run_id, settings) VALUES (?, ?)",
            (run_id, json.dumps(settings)),
        )


def _validate_nonempty_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _validate_step_index(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("step_index must be a positive integer")
    return value


def _json_object(value: object, name: str) -> str:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    try:
        return json.dumps(value, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must contain JSON values") from error


@contextmanager
def _write_transaction():
    """Run one short write transaction and roll it back on every error."""
    with closing(sqlite3.connect(DATABASE_PATH, autocommit=True)) as database:
        database.execute("PRAGMA foreign_keys = ON")
        try:
            database.execute("BEGIN IMMEDIATE")
            yield database
            database.execute("COMMIT")
        except BaseException:
            if database.in_transaction:
                database.execute("ROLLBACK")
            raise


def create_workflow_run(
    run_id: str,
    config_path: str,
    config_hash: str,
    step_count: int,
    started_at: str,
) -> None:
    """Persist a workflow run before the runner begins its first step."""
    _validate_nonempty_text(run_id, "run_id")
    _validate_nonempty_text(config_path, "config_path")
    _validate_nonempty_text(config_hash, "config_hash")
    _validate_nonempty_text(started_at, "started_at")
    if not isinstance(step_count, int) or isinstance(step_count, bool) or step_count < 0:
        raise ValueError("step_count must be a nonnegative integer")

    with _write_transaction() as database:
        database.execute(
            """
            INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
            VALUES (?, ?, ?, ?, ?, 'running')
            """,
            (run_id, config_path, config_hash, step_count, started_at),
        )


def record_step_start(
    run_id: str, step_name: str, step_index: int, started_at: str
) -> StepExecution:
    """Allocate a step version and save its running status atomically."""
    _validate_nonempty_text(run_id, "run_id")
    _validate_nonempty_text(step_name, "step_name")
    step_index = _validate_step_index(step_index)
    _validate_nonempty_text(started_at, "started_at")

    with _write_transaction() as database:
        run = database.execute(
            "SELECT config_path, config_hash FROM workflow_run WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if run is None:
            raise ValueError(f"unknown workflow run: {run_id}")
        config_path, config_hash = run
        step = database.execute(
            "SELECT id, last_used_version, config_hash FROM step WHERE name = ?",
            (step_name,),
        ).fetchone()
        if step is None:
            cursor = database.execute(
                """
                INSERT INTO step (name, config_path, last_used_version, config_hash)
                VALUES (?, ?, '1', ?)
                """,
                (step_name, config_path, config_hash),
            )
            step_id, step_version = cursor.lastrowid, "1"
        else:
            step_id, last_version, last_hash = step
            if last_hash == config_hash and last_version is not None:
                step_version = last_version
            else:
                # Older databases may contain a nonnumeric version.  A changed
                # hash still gets a valid first observed version.
                try:
                    numeric_version = int(last_version) if last_version is not None else 0
                except (TypeError, ValueError):
                    numeric_version = 0
                step_version = str(max(0, numeric_version) + 1)
            database.execute(
                """
                UPDATE step
                SET config_path = ?, last_used_version = ?, config_hash = ?
                WHERE id = ?
                """,
                (config_path, step_version, config_hash, step_id),
            )

        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash)
            VALUES (?, ?, NULL, NULL, 'running', ?, ?, ?, ?)
            """,
            (run_id, step_id, started_at, step_index, step_version, config_hash),
        )

    return StepExecution(run_id, step_id, step_index, step_version, config_hash)


def record_step_outcome(
    execution: StepExecution,
    *,
    status: str,
    changed_at: str,
    duration_ns: int,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
    error_category: str | None,
    finish_run: bool,
) -> None:
    """Save a terminal step outcome and, when needed, its run outcome together."""
    if not isinstance(execution, StepExecution):
        raise ValueError("execution must be a StepExecution")
    if status not in TERMINAL_STEP_STATUSES:
        raise ValueError("status must be a terminal step status")
    _validate_nonempty_text(changed_at, "changed_at")
    if not isinstance(duration_ns, int) or isinstance(duration_ns, bool) or duration_ns < 0:
        raise ValueError("duration_ns must be a nonnegative integer")
    inputs_json = _json_object(inputs, "inputs")
    outputs_json = _json_object(outputs, "outputs")
    if error_category is not None:
        _validate_nonempty_text(error_category, "error_category")
    if not isinstance(finish_run, bool):
        raise ValueError("finish_run must be a boolean")

    with _write_transaction() as database:
        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash, duration_ns, inputs, outputs,
                 error_category)
            VALUES (?, ?, NULL, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                execution.run_id,
                execution.step_id,
                status,
                changed_at,
                execution.step_index,
                execution.step_version,
                execution.config_hash,
                duration_ns,
                inputs_json,
                outputs_json,
                error_category,
            ),
        )
        if finish_run:
            _finish_run(database, execution.run_id, status, changed_at)


def finish_workflow_run(run_id: str, status: str, finished_at: str) -> None:
    """Mark a running workflow as terminal without adding a step outcome."""
    _validate_nonempty_text(run_id, "run_id")
    if status not in TERMINAL_STEP_STATUSES:
        raise ValueError("status must be a terminal workflow status")
    _validate_nonempty_text(finished_at, "finished_at")

    with _write_transaction() as database:
        _finish_run(database, run_id, status, finished_at)


def _finish_run(database: sqlite3.Connection, run_id: str, status: str, finished_at: str) -> None:
    try:
        updated = database.execute(
            """
            UPDATE workflow_run
            SET status = ?, finished_at = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (status, finished_at, run_id),
        ).rowcount
    except sqlite3.Error as error:
        raise RunOutcomeWriteError("could not save workflow run outcome") from error
    if updated != 1:
        raise RunOutcomeWriteError("workflow run is not running")


def read_run_history(run_id: str) -> RunHistory | None:
    """Return one consistent saved-history snapshot without creating or migrating a DB."""
    _validate_nonempty_text(run_id, "run_id")
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")

    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN")
        try:
            tables = {
                row[0]
                for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            settings_saved = False
            if "run_settings" in tables:
                settings_saved = database.execute(
                    "SELECT 1 FROM run_settings WHERE run_id = ?", (run_id,)
                ).fetchone()
            settings_saved = settings_saved is not None

            run_row = None
            if "workflow_run" in tables:
                run_row = database.execute(
                    """
                    SELECT run_id, config_path, config_hash, step_count, started_at, finished_at, status
                    FROM workflow_run WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()
            if run_row is None:
                if "worklog" not in tables or "step" not in tables:
                    return None
                legacy_rows = database.execute(
                    """
                    SELECT worklog.id, worklog.status, worklog.changed_at, step.name AS step_name
                    FROM worklog
                    JOIN step ON step.id = worklog.step_id
                    WHERE worklog.run_id = ?
                    ORDER BY worklog.id
                    """,
                    (run_id,),
                ).fetchall()
                if not legacy_rows and not settings_saved:
                    return None

            if run_row is None and not legacy_rows:
                run = {
                    "run_id": run_id,
                    "config_path": None,
                    "config_hash": None,
                    "step_count": None,
                    "started_at": None,
                    "finished_at": None,
                    "status": "settings_saved",
                }
                return RunHistory(run, settings_saved, (), True)

            if run_row is None:
                run = {
                    "run_id": run_id,
                    "config_path": None,
                    "config_hash": None,
                    "step_count": None,
                    "started_at": None,
                    "finished_at": None,
                    "status": legacy_rows[-1]["status"],
                }
                steps = tuple(
                    {
                        "step_name": row["step_name"],
                        "step_index": None,
                        "step_version": None,
                        "status": row["status"],
                        "changed_at": row["changed_at"],
                        "duration_ns": None,
                        "inputs": None,
                        "outputs": None,
                        "error_category": None,
                    }
                    for row in legacy_rows
                )
                return RunHistory(run, settings_saved, steps, False)

            steps: tuple[dict[str, Any], ...] = ()
            if "worklog" in tables:
                rows = database.execute(
                    """
                    SELECT worklog.step_index, worklog.step_version, worklog.status,
                           worklog.changed_at, worklog.duration_ns, worklog.inputs,
                           worklog.outputs, worklog.error_category, step.name AS step_name
                    FROM worklog
                    JOIN step ON step.id = worklog.step_id
                    WHERE worklog.run_id = ? AND worklog.origin_id IS NULL
                    ORDER BY worklog.step_index, worklog.id
                    """,
                    (run_id,),
                ).fetchall()
                steps = tuple(
                    {
                        "step_name": row["step_name"],
                        "step_index": row["step_index"],
                        "step_version": row["step_version"],
                        "status": row["status"],
                        "changed_at": row["changed_at"],
                        "duration_ns": row["duration_ns"],
                        "inputs": json.loads(row["inputs"]) if row["inputs"] else None,
                        "outputs": json.loads(row["outputs"]) if row["outputs"] else None,
                        "error_category": row["error_category"],
                    }
                    for row in rows
                )
            return RunHistory(dict(run_row), settings_saved, steps, False)
        finally:
            database.execute("ROLLBACK")


if __name__ == "__main__":
    apply_migrations()
