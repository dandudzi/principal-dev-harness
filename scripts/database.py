import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


DATABASE_PATH = Path.cwd().resolve() / ".harness" / "db.sqlite3"
MIGRATIONS_PATH = Path(__file__).resolve().parent / "migrations"
TERMINAL_STEP_STATUSES = frozenset(("succeeded", "failed", "interrupted"))
WORKFLOW_RETRY_LIMIT = 3
PRIVATE_HISTORY_FIELDS = frozenset(
    ("credential", "credentials", "password", "secret", "session", "session_id", "token")
)


@dataclass(frozen=True)
class StepExecution:
    """The committed runner start record for one configured step."""

    run_id: str
    step_id: int
    step_index: int
    step_version: str
    config_hash: str
    attempt: int


@dataclass(frozen=True)
class InteractiveHandoffState:
    """The saved state of one interactive workflow step attempt."""

    execution: StepExecution
    launch_id: str
    phase: str
    exit_event_id: int | None
    duration_ns: int | None
    exit_code: int | None
    launch_error: str | None


class RunOutcomeWriteError(sqlite3.Error):
    """The atomic final workflow-run update could not be saved."""


class ResumeStateUnavailable(ValueError):
    """A known run does not contain enough state to resume safely."""


class UnsupportedSchema(sqlite3.Error):
    """The database was created by a newer harness version."""


@dataclass(frozen=True)
class ResumeState:
    """The durable state needed to continue one workflow run locally."""

    run_id: str
    config_path: str
    config_hash: str
    checkout_path: str
    working_directory: str
    cli_settings: dict[str, str]
    completed_steps: int
    step_count: int
    status: str
    settings: dict[str, str] | None
    harness_version: str


@dataclass(frozen=True)
class AgentSession:
    """A safe reference to an external agent harness session."""

    provider: str
    session_id: str


@dataclass(frozen=True)
class RunHistory:
    """A read-only snapshot of one saved workflow run."""

    run: dict[str, Any]
    settings_saved: bool
    steps: tuple[dict[str, Any], ...]
    legacy_settings_only: bool
    handoff: InteractiveHandoffState | None = None
    diagnostics: tuple[dict[str, Any], ...] = ()
    accepted_items: tuple[dict[str, Any], ...] = ()


def _history_observation(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None

    def redact(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: redact(nested)
                for key, nested in item.items()
                if key.casefold() not in PRIVATE_HISTORY_FIELDS
            }
        if isinstance(item, list):
            return [redact(nested) for nested in item]
        return item

    return redact(json.loads(value))


def apply_migrations() -> None:
    migrations = sorted(MIGRATIONS_PATH.glob("[0-9][0-9][0-9][0-9]_migration.sql"))
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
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


def _validate_nonempty_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _validate_step_index(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("step_index must be a positive integer")
    return value


def _validate_item(value: object) -> tuple[str, str]:
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError("item must be a type and key pair")
    item_type = _validate_nonempty_text(value[0], "item type")
    item_key = _validate_nonempty_text(value[1], "item key")
    return item_type, item_key


def _json_object(value: object, name: str) -> str:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    try:
        return json.dumps(value, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must contain JSON values") from error


def _json_string_dict(value: object, name: str) -> str:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise ValueError(f"{name} must be a JSON object with string values")
    return _json_object(value, name)


def _validate_absolute_path(value: object, name: str) -> str:
    path = _validate_nonempty_text(value, name)
    if not Path(path).is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    return path


def _supported_schema_version() -> int:
    migrations = [
        int(migration.name[:4])
        for migration in MIGRATIONS_PATH.glob("[0-9][0-9][0-9][0-9]_migration.sql")
    ]
    if not migrations:
        raise RuntimeError("no database migrations are available")
    return max(migrations)


def _require_supported_schema(database: sqlite3.Connection) -> None:
    (database_version,) = database.execute("PRAGMA user_version").fetchone()
    supported_version = _supported_schema_version()
    if database_version > supported_version:
        raise UnsupportedSchema(
            f"database schema {database_version} is newer than supported schema {supported_version}"
        )


@contextmanager
def _write_transaction():
    """Run one short write transaction and roll it back on every error."""
    with closing(sqlite3.connect(DATABASE_PATH, autocommit=True)) as database:
        database.execute("PRAGMA foreign_keys = ON")
        try:
            database.execute("BEGIN IMMEDIATE")
            _require_supported_schema(database)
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
    *,
    harness_version: str,
    checkout_path: str,
    working_directory: str,
    cli_settings: dict[str, str],
) -> None:
    """Persist a workflow run before the runner begins its first step."""
    _validate_nonempty_text(run_id, "run_id")
    _validate_nonempty_text(config_path, "config_path")
    _validate_nonempty_text(config_hash, "config_hash")
    _validate_nonempty_text(started_at, "started_at")
    harness_version = _validate_nonempty_text(harness_version, "harness_version")
    checkout_path = _validate_absolute_path(checkout_path, "checkout_path")
    working_directory = _validate_absolute_path(working_directory, "working_directory")
    cli_settings_json = _json_string_dict(cli_settings, "cli_settings")
    if not isinstance(step_count, int) or isinstance(step_count, bool) or step_count < 0:
        raise ValueError("step_count must be a nonnegative integer")

    with _write_transaction() as database:
        database.execute(
            """
            INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status, harness_version)
            VALUES (?, ?, ?, ?, ?, 'running', ?)
            """,
            (run_id, config_path, config_hash, step_count, started_at, harness_version),
        )
        database.execute(
            """
            INSERT INTO workflow_run_state
                (run_id, checkout_path, working_directory, cli_settings, completed_steps)
            VALUES (?, ?, ?, ?, 0)
            """,
            (run_id, checkout_path, working_directory, cli_settings_json),
        )


def _next_step_attempt(database: sqlite3.Connection, run_id: str, step_index: int) -> int:
    (latest_attempt,) = database.execute(
        """
        SELECT COALESCE(MAX(attempt), 0)
        FROM worklog
        WHERE run_id = ? AND step_index = ? AND origin_id IS NULL
          AND record_kind = 'step_status'
        """,
        (run_id, step_index),
    ).fetchone()
    return int(latest_attempt) + 1


def read_accepted_items(run_id: str) -> set[tuple[str, str]]:
    """Read accepted missing items for a run without changing its database."""
    _validate_nonempty_text(run_id, "run_id")
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        _require_supported_schema(database)
        columns = {row[1] for row in database.execute("PRAGMA table_info(worklog)")}
        if "record_kind" not in columns:
            return set()
        return {
            (item_type, item_key)
            for item_type, item_key in database.execute(
                """
                SELECT item_type, item_key FROM worklog
                WHERE run_id = ? AND record_kind = 'accepted_item'
                """,
                (run_id,),
            )
        }


def record_accepted_items(
    run_id: str,
    step_index: int,
    direction: str,
    items: tuple[tuple[str, str], ...],
    changed_at: str,
) -> None:
    """Persist accepted missing items once per run, type, and key."""
    _validate_nonempty_text(run_id, "run_id")
    step_index = _validate_step_index(step_index)
    if direction not in {"input", "output"}:
        raise ValueError("direction must be input or output")
    if not isinstance(items, tuple):
        raise ValueError("items must be a tuple")
    accepted = tuple(_validate_item(item) for item in items)
    _validate_nonempty_text(changed_at, "changed_at")
    with _write_transaction() as database:
        if database.execute(
            "SELECT 1 FROM workflow_run WHERE run_id = ?", (run_id,)
        ).fetchone() is None:
            raise ValueError(f"unknown workflow run: {run_id}")
        for item_type, item_key in accepted:
            database.execute(
                """
                INSERT INTO worklog
                    (run_id, changed_at, step_index, record_kind, item_type, item_key, item_direction)
                VALUES (?, ?, ?, 'accepted_item', ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (run_id, changed_at, step_index, item_type, item_key, direction),
            )


def count_workflow_retries(run_id: str, step_index: int, error_category: str) -> int:
    """Count approved restarts for one step and stable error category."""
    _validate_nonempty_text(run_id, "run_id")
    step_index = _validate_step_index(step_index)
    error_category = _validate_nonempty_text(error_category, "error_category")
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        _require_supported_schema(database)
        columns = {row[1] for row in database.execute("PRAGMA table_info(worklog)")}
        if "retry_from_step_index" not in columns:
            return 0
        (count,) = database.execute(
            """
            SELECT COUNT(*) FROM worklog
            WHERE run_id = ? AND step_index = ? AND error_category = ?
              AND record_kind = 'step_status' AND retry_from_step_index IS NOT NULL
            """,
            (run_id, step_index, error_category),
        ).fetchone()
    return int(count)


def record_step_start(
    run_id: str,
    step_name: str,
    step_index: int,
    started_at: str,
    *,
    interactive_launch_id: str | None = None,
) -> StepExecution:
    """Allocate a step version and save its running status atomically."""
    _validate_nonempty_text(run_id, "run_id")
    _validate_nonempty_text(step_name, "step_name")
    step_index = _validate_step_index(step_index)
    _validate_nonempty_text(started_at, "started_at")
    if interactive_launch_id is not None:
        _validate_nonempty_text(interactive_launch_id, "interactive_launch_id")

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

        attempt = _next_step_attempt(database, run_id, step_index)
        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash, attempt)
            VALUES (?, ?, NULL, NULL, 'running', ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                step_id,
                started_at,
                step_index,
                step_version,
                config_hash,
                attempt,
            ),
        )
        if interactive_launch_id is not None:
            inserted = database.execute(
                """
                INSERT INTO workflow_interactive_handoff
                    (run_id, step_index, attempt, launch_id, phase)
                SELECT state.run_id, ?, ?, ?, 'ready'
                FROM workflow_run_state AS state
                JOIN workflow_run AS run ON run.run_id = state.run_id
                WHERE state.run_id = ? AND state.completed_steps = ?
                  AND run.status = 'running' AND run.step_count >= state.completed_steps + 1
                """,
                (step_index, attempt, interactive_launch_id, run_id, step_index - 1),
            ).rowcount
            if inserted != 1:
                raise RunOutcomeWriteError("interactive handoff does not match workflow progress")

    return StepExecution(
        run_id,
        step_id,
        step_index,
        step_version,
        config_hash,
        attempt,
    )


def _validate_handoff(handoff: object) -> InteractiveHandoffState:
    if not isinstance(handoff, InteractiveHandoffState):
        raise ValueError("handoff must be an InteractiveHandoffState")
    if not isinstance(handoff.execution, StepExecution):
        raise ValueError("handoff execution must be a StepExecution")
    _validate_nonempty_text(handoff.launch_id, "handoff launch_id")
    if handoff.phase not in {"ready", "launched", "exited"}:
        raise ValueError("handoff phase is invalid")
    if handoff.phase == "exited":
        if (
            not isinstance(handoff.exit_event_id, int)
            or isinstance(handoff.exit_event_id, bool)
            or handoff.exit_event_id < 1
            or not isinstance(handoff.duration_ns, int)
            or isinstance(handoff.duration_ns, bool)
            or handoff.duration_ns < 0
        ):
            raise ValueError("exited handoff state is invalid")
        if (handoff.exit_code is None) == (handoff.launch_error is None):
            raise ValueError("exited handoff result is invalid")
        if handoff.exit_code is not None and (
            not isinstance(handoff.exit_code, int) or isinstance(handoff.exit_code, bool)
        ):
            raise ValueError("exited handoff result is invalid")
        if handoff.launch_error is not None:
            _validate_nonempty_text(handoff.launch_error, "handoff launch_error")
    elif (
        handoff.exit_event_id is not None
        or handoff.duration_ns is not None
        or handoff.exit_code is not None
        or handoff.launch_error is not None
    ):
        raise ValueError("open handoff state is invalid")
    return handoff


def _interactive_exit_result(
    event_type: object,
    event_name: object,
    payload: object,
    execution: StepExecution,
    launch_id: str,
) -> tuple[int | None, str | None]:
    if event_type != "IntegrationEvent" or event_name != "InteractiveLaunchFinished":
        raise ValueError("interactive handoff event is invalid")
    try:
        event_payload = json.loads(payload)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("interactive handoff event payload is invalid") from error
    if not isinstance(event_payload, dict) or (
        event_payload.get("run_id") != execution.run_id
        or event_payload.get("step_index") != execution.step_index
        or event_payload.get("attempt") != execution.attempt
        or event_payload.get("launch_id") != launch_id
    ):
        raise ValueError("interactive handoff event payload is invalid")
    exit_code = event_payload.get("exit_code")
    launch_error = event_payload.get("launch_error")
    if (exit_code is None) == (launch_error is None):
        raise ValueError("interactive handoff event payload is invalid")
    if exit_code is not None and (not isinstance(exit_code, int) or isinstance(exit_code, bool)):
        raise ValueError("interactive handoff event payload is invalid")
    if launch_error is not None:
        _validate_nonempty_text(launch_error, "interactive handoff launch_error")
    return exit_code, launch_error


def _handoff_state_from_row(row: sqlite3.Row | tuple[Any, ...]) -> InteractiveHandoffState:
    (
        run_id,
        step_id,
        step_index,
        step_version,
        config_hash,
        attempt,
        launch_id,
        phase,
        exit_event_id,
        duration_ns,
        event_type,
        event_name,
        payload,
    ) = row
    exit_code: int | None = None
    launch_error: str | None = None
    execution = StepExecution(run_id, step_id, step_index, step_version, config_hash, attempt)
    if phase == "exited":
        exit_code, launch_error = _interactive_exit_result(
            event_type, event_name, payload, execution, launch_id
        )
    state = InteractiveHandoffState(
        execution,
        launch_id,
        phase,
        exit_event_id,
        duration_ns,
        exit_code,
        launch_error,
    )
    return _validate_handoff(state)


def load_interactive_handoff(run_id: str) -> InteractiveHandoffState | None:
    """Return the pending interactive handoff for a run without changing it."""
    _validate_nonempty_text(run_id, "run_id")
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        _require_supported_schema(database)
        tables = {
            row[0]
            for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "workflow_interactive_handoff" not in tables:
            return None
        row = database.execute(
            """
            SELECT handoff.run_id, start.step_id, handoff.step_index, start.step_version,
                   start.config_hash, handoff.attempt, handoff.launch_id, handoff.phase,
                   handoff.exit_event_id, handoff.duration_ns, event.type, event.name, event.payload
            FROM workflow_interactive_handoff AS handoff
            JOIN worklog AS start
              ON start.run_id = handoff.run_id
             AND start.step_index = handoff.step_index
             AND start.attempt = handoff.attempt
             AND start.origin_id IS NULL
             AND start.status = 'running'
            LEFT JOIN event ON event.id = handoff.exit_event_id
            WHERE handoff.run_id = ?
            """,
            (run_id,),
        ).fetchone()
    return _handoff_state_from_row(row) if row is not None else None


def record_run_diagnostic(
    run_id: str,
    stage: str,
    result: str,
    *,
    execution: StepExecution | None = None,
    launch_id: str | None = None,
    codex_pid: int | None = None,
    agent_harness: str | None = None,
    agent_pid: int | None = None,
    agent_session_id: str | None = None,
    exit_code: int | None = None,
    lock_path: Path | None = None,
) -> None:
    """Append a checkpoint without taking a workflow lock or delaying recovery."""
    occurred_at = datetime.now(UTC).isoformat()
    diagnostic_agent_pid = agent_pid if agent_pid is not None else codex_pid
    diagnostic_agent_harness = agent_harness
    if diagnostic_agent_harness is None and (
        codex_pid is not None or stage in {"codex_started", "codex_exit"}
    ):
        diagnostic_agent_harness = "codex"
    uri = f"{DATABASE_PATH.as_uri()}?mode=rw"
    try:
        with closing(sqlite3.connect(uri, uri=True, autocommit=True, timeout=0.1)) as database:
            database.execute("PRAGMA foreign_keys = ON")
            tables = {
                row[0]
                for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if execution is None:
                # Resume can be blocked before it can load the full handoff state.
                pending = database.execute(
                    """
                    SELECT step_index, attempt FROM workflow_interactive_handoff
                    WHERE run_id = ? AND (
                        (? IS NULL AND phase = 'exited') OR launch_id = ?
                    )
                    """,
                    (run_id, launch_id, launch_id),
                ).fetchone()
                if pending is None:
                    return
                step_index, attempt = pending
            else:
                step_index, attempt = execution.step_index, execution.attempt
            if "run_diagnostic" in tables:
                database.execute(
                    """
                    INSERT INTO run_diagnostic (
                        run_id, step_index, attempt, occurred_at, stage, result,
                        process_id, codex_pid, exit_code, lock_path
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, (
                        SELECT codex_pid FROM run_diagnostic
                        WHERE run_id = ? AND step_index = ? AND attempt = ? AND codex_pid IS NOT NULL
                        ORDER BY id DESC LIMIT 1
                    )), ?, ?)
                    """,
                    (run_id, step_index, attempt, occurred_at, stage, result,
                     os.getpid(), diagnostic_agent_pid, run_id, step_index, attempt,
                     exit_code, str(lock_path) if lock_path is not None else None),
                )
            else:
                worklog_columns = {
                    row[1] for row in database.execute("PRAGMA table_info(worklog)")
                }
                if "diagnostic_agent_pid" in worklog_columns:
                    database.execute(
                        """
                        INSERT INTO worklog (
                            run_id, changed_at, step_index, attempt, record_kind,
                            diagnostic_stage, diagnostic_result, diagnostic_process_id,
                            diagnostic_agent_harness, diagnostic_agent_pid, diagnostic_agent_session_id,
                            diagnostic_exit_code, diagnostic_lock_path
                        )
                        VALUES (?, ?, ?, ?, 'handoff_diagnostic', ?, ?, ?,
                                COALESCE(?, (
                                    SELECT diagnostic_agent_harness FROM worklog
                                    WHERE run_id = ? AND step_index = ? AND attempt = ?
                                      AND record_kind = 'handoff_diagnostic'
                                      AND diagnostic_agent_harness IS NOT NULL
                                    ORDER BY id DESC LIMIT 1
                                )),
                                COALESCE(?, (
                                    SELECT diagnostic_agent_pid FROM worklog
                                    WHERE run_id = ? AND step_index = ? AND attempt = ?
                                      AND record_kind = 'handoff_diagnostic'
                                      AND diagnostic_agent_pid IS NOT NULL
                                    ORDER BY id DESC LIMIT 1
                                )),
                                COALESCE(?, (
                                    SELECT diagnostic_agent_session_id FROM worklog
                                    WHERE run_id = ? AND step_index = ? AND attempt = ?
                                      AND record_kind = 'handoff_diagnostic'
                                      AND diagnostic_agent_session_id IS NOT NULL
                                    ORDER BY id DESC LIMIT 1
                                )), ?, ?)
                        """,
                        (
                            run_id, occurred_at, step_index, attempt, stage, result, os.getpid(),
                            diagnostic_agent_harness, run_id, step_index, attempt,
                            diagnostic_agent_pid, run_id, step_index, attempt,
                            agent_session_id, run_id, step_index, attempt,
                            exit_code, str(lock_path) if lock_path is not None else None,
                        ),
                    )
                else:
                    database.execute(
                        """
                        INSERT INTO worklog (
                            run_id, changed_at, step_index, attempt, record_kind,
                            diagnostic_stage, diagnostic_result, diagnostic_process_id,
                            diagnostic_codex_pid, diagnostic_exit_code, diagnostic_lock_path
                        )
                        VALUES (?, ?, ?, ?, 'handoff_diagnostic', ?, ?, ?, COALESCE(?, (
                            SELECT diagnostic_codex_pid FROM worklog
                            WHERE run_id = ? AND step_index = ? AND attempt = ?
                              AND record_kind = 'handoff_diagnostic'
                              AND diagnostic_codex_pid IS NOT NULL
                            ORDER BY id DESC LIMIT 1
                        )), ?, ?)
                        """,
                        (run_id, occurred_at, step_index, attempt, stage, result,
                         os.getpid(), diagnostic_agent_pid, run_id, step_index, attempt,
                         exit_code, str(lock_path) if lock_path is not None else None),
                    )
    except sqlite3.Error:
        # Older databases and write contention can both prevent diagnostics.
        # The workflow operation or its original error takes precedence.
        return


def claim_interactive_handoff(handoff: InteractiveHandoffState) -> bool:
    """Claim one ready handoff for its terminal launcher."""
    handoff = _validate_handoff(handoff)
    if handoff.phase != "ready":
        return False
    with _write_transaction() as database:
        claimed = database.execute(
            """
            UPDATE workflow_interactive_handoff AS handoff
            SET phase = 'launched'
            WHERE run_id = ? AND step_index = ? AND attempt = ? AND launch_id = ?
              AND phase = 'ready'
              AND EXISTS (
                  SELECT 1 FROM workflow_run_state AS state
                  JOIN workflow_run AS run ON run.run_id = state.run_id
                  WHERE state.run_id = handoff.run_id AND run.status = 'running'
                    AND state.completed_steps = handoff.step_index - 1
              )
            """,
            (
                handoff.execution.run_id,
                handoff.execution.step_index,
                handoff.execution.attempt,
                handoff.launch_id,
            ),
        ).rowcount
    return claimed == 1


def record_interactive_exit(
    handoff: InteractiveHandoffState,
    *,
    exit_code: int | None,
    launch_error: str | None,
    changed_at: str,
    duration_ns: int,
) -> bool:
    """Save one terminal-launch result and its integration event atomically."""
    handoff = _validate_handoff(handoff)
    if handoff.phase not in {"ready", "launched"}:
        return False
    if (exit_code is None) == (launch_error is None):
        raise ValueError("provide exactly one of exit_code or launch_error")
    if exit_code is not None and (
        not isinstance(exit_code, int) or isinstance(exit_code, bool)
    ):
        raise ValueError("exit_code must be an integer")
    if launch_error is not None:
        _validate_nonempty_text(launch_error, "launch_error")
    _validate_nonempty_text(changed_at, "changed_at")
    if not isinstance(duration_ns, int) or isinstance(duration_ns, bool) or duration_ns < 0:
        raise ValueError("duration_ns must be a nonnegative integer")

    execution = handoff.execution
    with _write_transaction() as database:
        current = database.execute(
            """
            SELECT 1
            FROM workflow_interactive_handoff AS handoff
            JOIN workflow_run AS run ON run.run_id = handoff.run_id AND run.status = 'running'
            JOIN workflow_run_state AS state ON state.run_id = handoff.run_id
            WHERE handoff.run_id = ? AND handoff.step_index = ? AND handoff.attempt = ?
              AND handoff.launch_id = ? AND handoff.phase = 'launched'
              AND state.completed_steps = handoff.step_index - 1
              AND EXISTS (
                  SELECT 1 FROM worklog AS start
                  WHERE start.run_id = handoff.run_id
                    AND start.step_index = handoff.step_index
                    AND start.attempt = handoff.attempt
                    AND start.origin_id IS NULL AND start.status = 'running'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM worklog AS outcome
                  WHERE outcome.run_id = handoff.run_id
                    AND outcome.step_index = handoff.step_index
                    AND outcome.attempt = handoff.attempt
                    AND outcome.status IN ('succeeded', 'failed', 'interrupted')
              )
            """,
            (execution.run_id, execution.step_index, execution.attempt, handoff.launch_id),
        ).fetchone()
        if current is None:
            return False
        payload = {
            "run_id": execution.run_id,
            "step_index": execution.step_index,
            "attempt": execution.attempt,
            "launch_id": handoff.launch_id,
        }
        if exit_code is not None:
            payload["exit_code"] = exit_code
        else:
            payload["launch_error"] = launch_error
        event = database.execute(
            """
            INSERT INTO event (type, name, payload, occurred_at)
            VALUES ('IntegrationEvent', 'InteractiveLaunchFinished', ?, ?)
            """,
            (_json_object(payload, "interactive exit payload"), changed_at),
        )
        updated = database.execute(
            """
            UPDATE workflow_interactive_handoff
            SET phase = 'exited', exit_event_id = ?, duration_ns = ?
            WHERE run_id = ? AND step_index = ? AND attempt = ? AND launch_id = ?
              AND phase = 'launched'
            """,
            (
                event.lastrowid,
                duration_ns,
                execution.run_id,
                execution.step_index,
                execution.attempt,
                handoff.launch_id,
            ),
        ).rowcount
        if updated != 1:
            raise RunOutcomeWriteError("interactive handoff changed during exit recording")
    return True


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
    run_settings: dict[str, str] | None = None,
    handoff: InteractiveHandoffState | None = None,
    retry_from_step_index: int | None = None,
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
    if retry_from_step_index is not None:
        retry_from_step_index = _validate_step_index(retry_from_step_index)
        if status != "interrupted" or error_category is None:
            raise ValueError("a retry requires an interrupted outcome and error category")
        if retry_from_step_index > execution.step_index:
            raise ValueError("retry start cannot follow its interrupted step")
        if finish_run:
            raise ValueError("a retry cannot finish its workflow run")
    if run_settings is not None and status != "succeeded":
        raise ValueError("run_settings require a succeeded step")
    run_settings_json = (
        _json_string_dict(run_settings, "run_settings") if run_settings is not None else None
    )
    if handoff is not None:
        handoff = _validate_handoff(handoff)
        if handoff.phase != "exited" or handoff.execution != execution:
            raise ValueError("handoff does not identify an exited step execution")
        if duration_ns != handoff.duration_ns:
            raise ValueError("handoff duration does not match step outcome")

    with _write_transaction() as database:
        if retry_from_step_index is not None:
            (retry_count,) = database.execute(
                """
                SELECT COUNT(*) FROM worklog
                WHERE run_id = ? AND step_index = ? AND error_category = ?
                  AND record_kind = 'step_status' AND retry_from_step_index IS NOT NULL
                """,
                (execution.run_id, execution.step_index, error_category),
            ).fetchone()
            if retry_count >= WORKFLOW_RETRY_LIMIT:
                raise RunOutcomeWriteError("workflow retry limit is reached")
            state = database.execute(
                """
                SELECT state.completed_steps
                FROM workflow_run_state AS state
                JOIN workflow_run AS run ON run.run_id = state.run_id
                WHERE state.run_id = ? AND run.status = 'running'
                """,
                (execution.run_id,),
            ).fetchone()
            if state is None or state[0] != execution.step_index - 1:
                raise RunOutcomeWriteError("workflow retry progress is inconsistent")
            current_start = database.execute(
                """
                SELECT 1
                FROM worklog AS start
                WHERE start.run_id = ? AND start.step_id = ? AND start.step_index = ?
                  AND start.step_version = ? AND start.config_hash = ? AND start.attempt = ?
                  AND start.record_kind = 'step_status' AND start.origin_id IS NULL
                  AND start.status = 'running'
                  AND start.attempt = (
                      SELECT MAX(latest.attempt) FROM worklog AS latest
                      WHERE latest.run_id = start.run_id
                        AND latest.step_index = start.step_index
                        AND latest.record_kind = 'step_status'
                        AND latest.origin_id IS NULL
                        AND latest.status = 'running'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM worklog AS outcome
                      WHERE outcome.run_id = start.run_id
                        AND outcome.step_index = start.step_index
                        AND outcome.attempt = start.attempt
                        AND outcome.record_kind = 'step_status'
                        AND outcome.status IN ('succeeded', 'failed', 'interrupted')
                  )
                """,
                (
                    execution.run_id, execution.step_id, execution.step_index,
                    execution.step_version, execution.config_hash, execution.attempt,
                ),
            ).fetchone()
            if current_start is None:
                raise RunOutcomeWriteError("workflow retry attempt is no longer current")
            pending = database.execute(
                """
                SELECT phase FROM workflow_interactive_handoff
                WHERE run_id = ? AND phase IN ('ready', 'launched')
                """,
                (execution.run_id,),
            ).fetchone()
            if pending is not None:
                raise RunOutcomeWriteError("interactive handoff blocks workflow retry")
            exited = database.execute(
                """
                SELECT 1 FROM workflow_interactive_handoff
                WHERE run_id = ? AND step_index = ? AND attempt = ? AND phase = 'exited'
                """,
                (execution.run_id, execution.step_index, execution.attempt),
            ).fetchone()
            if (exited is None) != (handoff is None):
                raise RunOutcomeWriteError("interactive handoff does not match workflow retry")
        origin_id = None
        if handoff is not None:
            current = database.execute(
                """
                SELECT event.type, event.name, event.payload
                FROM workflow_interactive_handoff AS handoff
                JOIN event ON event.id = handoff.exit_event_id
                WHERE handoff.run_id = ? AND handoff.step_index = ? AND handoff.attempt = ?
                  AND handoff.launch_id = ? AND handoff.phase = 'exited'
                  AND handoff.exit_event_id = ? AND handoff.duration_ns = ?
                """,
                (
                    execution.run_id,
                    execution.step_index,
                    execution.attempt,
                    handoff.launch_id,
                    handoff.exit_event_id,
                    handoff.duration_ns,
                ),
            ).fetchone()
            if current is None:
                raise RunOutcomeWriteError("interactive handoff is not ready to apply")
            event_exit_code, event_launch_error = _interactive_exit_result(
                *current, execution, handoff.launch_id
            )
            if (
                event_exit_code != handoff.exit_code
                or event_launch_error != handoff.launch_error
            ):
                raise RunOutcomeWriteError("interactive handoff event does not match its state")
            origin_id = handoff.exit_event_id
        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash, duration_ns, inputs, outputs,
                 error_category, attempt, retry_from_step_index)
            VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                execution.run_id,
                execution.step_id,
                origin_id,
                status,
                changed_at,
                execution.step_index,
                execution.step_version,
                execution.config_hash,
                duration_ns,
                inputs_json,
                outputs_json,
                error_category,
                execution.attempt,
                retry_from_step_index,
            ),
        )
        if retry_from_step_index is not None:
            rewound = database.execute(
                """
                UPDATE workflow_run_state
                SET completed_steps = ?
                WHERE run_id = ? AND completed_steps = ?
                """,
                (retry_from_step_index - 1, execution.run_id, execution.step_index - 1),
            ).rowcount
            if rewound != 1:
                raise RunOutcomeWriteError("workflow retry progress is inconsistent")
        elif status == "succeeded":
            advanced = database.execute(
                """
                UPDATE workflow_run_state
                SET completed_steps = ?
                WHERE run_id = ? AND completed_steps = ?
                """,
                (execution.step_index, execution.run_id, execution.step_index - 1),
            ).rowcount
            if advanced != 1:
                raise RunOutcomeWriteError("workflow run progress is inconsistent")
        if run_settings_json is not None:
            database.execute(
                """
                INSERT INTO run_settings (run_id, settings) VALUES (?, ?)
                ON CONFLICT(run_id) DO UPDATE SET settings = excluded.settings
                """,
                (execution.run_id, run_settings_json),
            )
        if finish_run:
            _finish_run(database, execution.run_id, status, changed_at)
        if handoff is not None:
            removed = database.execute(
                """
                DELETE FROM workflow_interactive_handoff
                WHERE run_id = ? AND step_index = ? AND attempt = ? AND launch_id = ?
                  AND phase = 'exited' AND exit_event_id = ?
                """,
                (
                    execution.run_id,
                    execution.step_index,
                    execution.attempt,
                    handoff.launch_id,
                    handoff.exit_event_id,
                ),
            ).rowcount
            if removed != 1:
                raise RunOutcomeWriteError("interactive handoff changed during outcome recording")


def abandon_interactive_handoff(handoff: InteractiveHandoffState, changed_at: str) -> bool:
    """Record an interrupted interactive attempt without finishing its workflow run."""
    handoff = _validate_handoff(handoff)
    if handoff.phase not in {"ready", "launched"}:
        return False
    _validate_nonempty_text(changed_at, "changed_at")
    execution = handoff.execution
    with _write_transaction() as database:
        current = database.execute(
            """
            SELECT 1
            FROM workflow_interactive_handoff
            WHERE run_id = ? AND step_index = ? AND attempt = ? AND launch_id = ?
              AND phase = ?
            """,
            (
                execution.run_id,
                execution.step_index,
                execution.attempt,
                handoff.launch_id,
                handoff.phase,
            ),
        ).fetchone()
        if current is None:
            return False
        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash, duration_ns, inputs, outputs,
                 error_category, attempt)
            VALUES (?, ?, NULL, 'running', 'interrupted', ?, ?, ?, ?, NULL, '{}', '{}',
                    'interrupted', ?)
            """,
            (
                execution.run_id,
                execution.step_id,
                changed_at,
                execution.step_index,
                execution.step_version,
                execution.config_hash,
                execution.attempt,
            ),
        )
        removed = database.execute(
            """
            DELETE FROM workflow_interactive_handoff
            WHERE run_id = ? AND step_index = ? AND attempt = ? AND launch_id = ?
              AND phase = ?
            """,
            (
                execution.run_id,
                execution.step_index,
                execution.attempt,
                handoff.launch_id,
                handoff.phase,
            ),
        ).rowcount
        if removed != 1:
            raise RunOutcomeWriteError("interactive handoff changed during abandonment")
    return True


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


def _decode_string_dict(value: object, name: str) -> dict[str, str]:
    if not isinstance(value, str):
        raise ResumeStateUnavailable(f"saved {name} is invalid")
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as error:
        raise ResumeStateUnavailable(f"saved {name} is invalid") from error
    if not isinstance(decoded, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in decoded.items()
    ):
        raise ResumeStateUnavailable(f"saved {name} is invalid")
    return decoded


def _known_legacy_run(
    database: sqlite3.Connection, tables: set[str], run_id: str
) -> bool:
    return (
        "run_settings" in tables
        and database.execute("SELECT 1 FROM run_settings WHERE run_id = ?", (run_id,)).fetchone()
        is not None
    ) or (
        "worklog" in tables
        and database.execute("SELECT 1 FROM worklog WHERE run_id = ?", (run_id,)).fetchone()
        is not None
    )


def _versioned_run_row(
    database: sqlite3.Connection, tables: set[str], run_id: str,
) -> tuple[Any, ...] | None:
    row = None
    if "workflow_run" in tables:
        columns = {column[1] for column in database.execute("PRAGMA table_info(workflow_run)")}
        version_column = "harness_version" if "harness_version" in columns else "NULL"
        row = database.execute(
            f"""
            SELECT run_id, config_path, config_hash, step_count, status, {version_column}
            FROM workflow_run WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
    if row is None:
        if _known_legacy_run(database, tables, run_id):
            raise ResumeStateUnavailable("workflow run predates resume state")
        return None
    if not isinstance(row[-1], str) or not row[-1]:
        raise ResumeStateUnavailable("workflow run has an unknown harness version")
    return row


def _read_run_version_from_database(database: sqlite3.Connection, run_id: str) -> str | None:
    database.execute("BEGIN")
    try:
        _require_supported_schema(database)
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        row = _versioned_run_row(database, tables, run_id)
        return row[-1] if row is not None else None
    finally:
        database.execute("ROLLBACK")


def _file_fingerprint(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        metadata = path.stat()
    except FileNotFoundError:
        return None
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _read_recovered_run_version(run_id: str) -> str | None:
    """Read a stable private copy when SQLite needs rollback-journal recovery."""
    journal_path = DATABASE_PATH.with_name(f"{DATABASE_PATH.name}-journal")
    before = (_file_fingerprint(DATABASE_PATH), _file_fingerprint(journal_path))
    if before[0] is None:
        raise FileNotFoundError("database does not exist")
    with TemporaryDirectory() as directory:
        copy_path = Path(directory) / DATABASE_PATH.name
        copy_journal_path = copy_path.with_name(f"{copy_path.name}-journal")
        shutil.copy2(DATABASE_PATH, copy_path)
        if before[1] is not None:
            shutil.copy2(journal_path, copy_journal_path)
        after = (_file_fingerprint(DATABASE_PATH), _file_fingerprint(journal_path))
        if before != after:
            raise sqlite3.OperationalError("database changed during read-only version preflight")
        with closing(sqlite3.connect(copy_path, autocommit=True)) as database:
            return _read_run_version_from_database(database, run_id)


def read_run_version(run_id: str) -> str | None:
    """Read a saved run version without changing the project database."""
    _validate_nonempty_text(run_id, "run_id")
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
            return _read_run_version_from_database(database, run_id)
    except sqlite3.OperationalError as error:
        readonly_rollback = getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", None)
        if getattr(error, "sqlite_errorcode", None) != readonly_rollback:
            raise
    return _read_recovered_run_version(run_id)


def _resume_state_from_database(database: sqlite3.Connection, run_id: str) -> ResumeState | None:
    tables = {
        row[0]
        for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    run = _versioned_run_row(database, tables, run_id)
    if run is None:
        return None
    if "workflow_run_state" not in tables:
        raise ResumeStateUnavailable("workflow run predates resume state")

    state = database.execute(
        """
        SELECT checkout_path, working_directory, cli_settings, completed_steps
        FROM workflow_run_state WHERE run_id = ?
        """,
        (run_id,),
    ).fetchone()
    if state is None:
        raise ResumeStateUnavailable("workflow run has no saved resume state")

    config_path, config_hash, step_count, status, harness_version = run[1:]
    checkout_path, working_directory, cli_settings_json, completed_steps = state
    try:
        _validate_nonempty_text(config_path, "config_path")
        _validate_nonempty_text(config_hash, "config_hash")
        checkout_path = _validate_absolute_path(checkout_path, "checkout_path")
        working_directory = _validate_absolute_path(working_directory, "working_directory")
    except ValueError as error:
        raise ResumeStateUnavailable("workflow run has invalid saved state") from error
    if (
        not isinstance(step_count, int)
        or isinstance(step_count, bool)
        or step_count < 0
        or not isinstance(completed_steps, int)
        or isinstance(completed_steps, bool)
        or not 0 <= completed_steps <= step_count
        or status not in {"running", "succeeded", "failed", "interrupted"}
    ):
        raise ResumeStateUnavailable("workflow run has invalid saved state")

    settings = None
    if "run_settings" in tables:
        setting_row = database.execute(
            "SELECT settings FROM run_settings WHERE run_id = ?", (run_id,)
        ).fetchone()
        if setting_row is not None:
            settings = _decode_string_dict(setting_row[0], "run settings")

    worklog_columns = {row[1] for row in database.execute("PRAGMA table_info(worklog)")}
    rewind_filter = """
          AND NOT EXISTS (
              SELECT 1 FROM worklog AS rewind
              WHERE rewind.run_id = worklog.run_id
                AND rewind.record_kind = 'step_status'
                AND rewind.retry_from_step_index IS NOT NULL
                AND rewind.retry_from_step_index <= worklog.step_index
                AND rewind.id > worklog.id
          )
    """ if "retry_from_step_index" in worklog_columns else ""
    rows = database.execute(
        """
        SELECT worklog.step_index, worklog.status
        FROM worklog
        LEFT JOIN event ON event.id = worklog.origin_id
        WHERE worklog.run_id = ?
          AND (
              worklog.origin_id IS NULL
              OR (event.type = 'IntegrationEvent' AND event.name = 'InteractiveLaunchFinished')
          )
          AND worklog.status IN ('succeeded', 'failed', 'interrupted')
        """ + rewind_filter + """
        ORDER BY worklog.step_index, worklog.attempt
        """,
        (run_id,),
    ).fetchall()
    outcomes = {step_index: outcome for step_index, outcome in rows}
    if any(outcomes.get(index) != "succeeded" for index in range(1, completed_steps + 1)):
        raise ResumeStateUnavailable("workflow run has an incomplete saved step prefix")
    if any(index is not None and index > completed_steps and outcome == "succeeded" for index, outcome in outcomes.items()):
        raise ResumeStateUnavailable("workflow run has inconsistent saved step progress")

    return ResumeState(
        run_id=run[0],
        config_path=config_path,
        config_hash=config_hash,
        checkout_path=checkout_path,
        working_directory=working_directory,
        cli_settings=_decode_string_dict(cli_settings_json, "command-line settings"),
        completed_steps=completed_steps,
        step_count=step_count,
        status=status,
        settings=settings,
        harness_version=harness_version,
    )


def _load_resume_state(read_write: bool, run_id: str) -> ResumeState | None:
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    mode = "rw" if read_write else "ro"
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        database.execute("BEGIN")
        try:
            _require_supported_schema(database)
            return _resume_state_from_database(database, run_id)
        finally:
            database.execute("ROLLBACK")


def load_resume_state(run_id: str) -> ResumeState | None:
    """Load a saved run without creating or migrating the local database.

    Read-only mode is preferred.  SQLite can only recover a hot rollback journal
    with write access, so resume makes one read-write retry for that exact error.
    """
    _validate_nonempty_text(run_id, "run_id")
    try:
        return _load_resume_state(False, run_id)
    except sqlite3.OperationalError as error:
        readonly_rollback = getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", None)
        if getattr(error, "sqlite_errorcode", None) != readonly_rollback:
            raise
    return _load_resume_state(True, run_id)


def read_resume_candidates(harness_version: str) -> Iterator[tuple[ResumeState, str, bool]]:
    """Read unfinished runs for this checkout, newest saved activity first."""
    if not DATABASE_PATH.exists():
        return

    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        database.execute("BEGIN")
        _require_supported_schema(database)
        columns = {row[1] for row in database.execute("PRAGMA table_info(workflow_run)")}
        if "harness_version" not in columns:
            return

        rows = database.execute(
            """
            WITH candidates AS (
                SELECT run.run_id, run.started_at, run.finished_at, state.completed_steps
                FROM workflow_run AS run
                JOIN workflow_run_state AS state USING (run_id)
                WHERE run.harness_version = ? AND state.checkout_path = ?
                  AND run.status IN ('running', 'failed', 'interrupted')
            ), activity AS (
                SELECT worklog.run_id, MAX(worklog.changed_at) AS changed_at
                FROM worklog JOIN candidates USING (run_id)
                GROUP BY worklog.run_id
            )
            SELECT run.run_id, MAX(
                run.started_at,
                COALESCE(run.finished_at, run.started_at),
                COALESCE(activity.changed_at, run.started_at),
                COALESCE(event.occurred_at, run.started_at)
            ) AS last_used,
            (handoff.phase = 'exited' AND event.type = 'IntegrationEvent'
             AND event.name = 'InteractiveLaunchFinished') AS resume_pending
            FROM candidates AS run
            LEFT JOIN activity USING (run_id)
            LEFT JOIN workflow_interactive_handoff AS handoff USING (run_id)
            LEFT JOIN event ON event.id = handoff.exit_event_id
            WHERE handoff.step_index IS NULL OR handoff.step_index = run.completed_steps + 1
            ORDER BY last_used DESC, run.started_at DESC, run.run_id
            """,
            (harness_version, str(DATABASE_PATH.parent.parent)),
        )
        for run_id, last_used, resume_pending in rows:
            try:
                state = _resume_state_from_database(database, run_id)
            except ResumeStateUnavailable:
                continue
            if state is not None:
                yield state, last_used, bool(resume_pending)


def reopen_workflow_run(state: ResumeState, changed_at: str) -> None:
    """Close any abandoned attempt and make a saved unfinished run active again."""
    if not isinstance(state, ResumeState):
        raise ValueError("state must be a ResumeState")
    _validate_nonempty_text(changed_at, "changed_at")
    if state.status == "succeeded":
        raise ValueError("a succeeded workflow run cannot reopen")

    with _write_transaction() as database:
        has_handoffs = database.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'workflow_interactive_handoff'
            """
        ).fetchone() is not None
        handoff_filter = """
              AND NOT EXISTS (
                  SELECT 1 FROM workflow_interactive_handoff AS handoff
                  WHERE handoff.run_id = start.run_id
                    AND handoff.step_index = start.step_index
                    AND handoff.attempt = start.attempt
              )
        """ if has_handoffs else ""
        database.execute(
            """
            INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at,
                 step_index, step_version, config_hash, duration_ns, inputs, outputs,
                 error_category, attempt)
            SELECT start.run_id, start.step_id, NULL, 'running', 'interrupted', ?,
                   start.step_index, start.step_version, start.config_hash, NULL,
                   '{}', '{}', 'interrupted', start.attempt
            FROM worklog AS start
            WHERE start.run_id = ? AND start.origin_id IS NULL AND start.status = 'running'
              AND NOT EXISTS (
                  SELECT 1 FROM worklog AS outcome
                  WHERE outcome.run_id = start.run_id
                    AND outcome.step_index = start.step_index
                    AND outcome.attempt = start.attempt
                    AND (
                        outcome.origin_id IS NULL
                        OR EXISTS (
                            SELECT 1 FROM event AS event
                            WHERE event.id = outcome.origin_id
                              AND event.type = 'IntegrationEvent'
                              AND event.name = 'InteractiveLaunchFinished'
                        )
                    )
                    AND outcome.status IN ('succeeded', 'failed', 'interrupted')
              )
            """ + handoff_filter,
            (changed_at, state.run_id),
        )
        reopened = database.execute(
            """
            UPDATE workflow_run
            SET status = 'running', finished_at = NULL
            WHERE run_id = ? AND status != 'succeeded'
            """,
            (state.run_id,),
        ).rowcount
        if reopened != 1:
            raise ResumeStateUnavailable("workflow run cannot reopen")


def save_step_session(run_id: str, step_index: int, provider: str, session_id: str) -> None:
    """Save or replace the external session reference for one workflow step."""
    _validate_nonempty_text(run_id, "run_id")
    step_index = _validate_step_index(step_index)
    _validate_nonempty_text(provider, "provider")
    _validate_nonempty_text(session_id, "session_id")
    with _write_transaction() as database:
        database.execute(
            """
            INSERT INTO workflow_step_session (run_id, step_index, provider, session_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(run_id, step_index) DO UPDATE SET
                provider = excluded.provider,
                session_id = excluded.session_id
            """,
            (run_id, step_index, provider, session_id),
        )


def load_step_session(run_id: str, step_index: int) -> AgentSession | None:
    """Return the session reference for one step without creating the database."""
    _validate_nonempty_text(run_id, "run_id")
    step_index = _validate_step_index(step_index)
    if not DATABASE_PATH.exists():
        raise FileNotFoundError("database does not exist")
    database_uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True, autocommit=True)) as database:
        _require_supported_schema(database)
        row = database.execute(
            """
            SELECT provider, session_id FROM workflow_step_session
            WHERE run_id = ? AND step_index = ?
            """,
            (run_id, step_index),
        ).fetchone()
    return AgentSession(*row) if row is not None else None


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
            _require_supported_schema(database)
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
                run_columns = {
                    row[1] for row in database.execute("PRAGMA table_info(workflow_run)")
                }
                harness_version = (
                    "harness_version" if "harness_version" in run_columns else "NULL"
                )
                run_row = database.execute(
                    f"""
                    SELECT run_id, config_path, config_hash, step_count, started_at, finished_at, status,
                           {harness_version} AS harness_version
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
                    "harness_version": None,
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
                    "harness_version": None,
                }
                steps = tuple(
                    {
                        "id": row["id"],
                        "record_kind": "step_status",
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

            handoff = None
            if "workflow_interactive_handoff" in tables:
                handoff_row = database.execute(
                    """
                    SELECT handoff.run_id, start.step_id, handoff.step_index, start.step_version,
                           start.config_hash, handoff.attempt, handoff.launch_id, handoff.phase,
                           handoff.exit_event_id, handoff.duration_ns,
                           event.type, event.name, event.payload
                    FROM workflow_interactive_handoff AS handoff
                    JOIN worklog AS start
                      ON start.run_id = handoff.run_id
                     AND start.step_index = handoff.step_index
                     AND start.attempt = handoff.attempt
                     AND start.origin_id IS NULL
                     AND start.status = 'running'
                    LEFT JOIN event ON event.id = handoff.exit_event_id
                    WHERE handoff.run_id = ?
                    """,
                    (run_id,),
                ).fetchone()
                if handoff_row is not None:
                    handoff = _handoff_state_from_row(handoff_row)

            steps: tuple[dict[str, Any], ...] = ()
            worklog_columns: set[str] = set()
            if "worklog" in tables:
                worklog_columns = {
                    row[1] for row in database.execute("PRAGMA table_info(worklog)")
                }
                attempt_column = "worklog.attempt" if "attempt" in worklog_columns else "NULL"
                retry_column = (
                    "worklog.retry_from_step_index" if "retry_from_step_index" in worklog_columns else "NULL"
                )
                rows = database.execute(
                    f"""
                    SELECT worklog.id, worklog.step_index, worklog.step_version, worklog.status,
                           worklog.changed_at, worklog.duration_ns, worklog.inputs,
                           worklog.outputs, worklog.error_category, step.name AS step_name,
                           {attempt_column} AS attempt, {retry_column} AS retry_from_step_index
                    FROM worklog
                    JOIN step ON step.id = worklog.step_id
                    LEFT JOIN event ON event.id = worklog.origin_id
                    WHERE worklog.run_id = ?
                      {"AND worklog.record_kind = 'step_status'" if "record_kind" in worklog_columns else ""}
                      AND (
                          worklog.origin_id IS NULL
                          OR (event.type = 'IntegrationEvent' AND event.name = 'InteractiveLaunchFinished')
                      )
                    ORDER BY worklog.changed_at, worklog.id
                    """,
                    (run_id,),
                ).fetchall()
                steps = tuple(
                    {
                        "id": row["id"],
                        "record_kind": "step_status",
                        "step_name": row["step_name"],
                        "step_index": row["step_index"],
                        "step_version": row["step_version"],
                        "attempt": row["attempt"],
                        "retry_from_step_index": row["retry_from_step_index"],
                        "status": row["status"],
                        "changed_at": row["changed_at"],
                        "duration_ns": row["duration_ns"],
                        "inputs": _history_observation(row["inputs"]),
                        "outputs": _history_observation(row["outputs"]),
                        "error_category": row["error_category"],
                    }
                    for row in rows
                )
            diagnostics = ()
            if "run_diagnostic" in tables:
                diagnostic_columns = {
                    row[1] for row in database.execute("PRAGMA table_info(run_diagnostic)")
                }
                agent_harness_column = (
                    "agent_harness"
                    if "agent_harness" in diagnostic_columns
                    else "CASE WHEN stage IN ('codex_started', 'codex_exit') OR codex_pid IS NOT NULL "
                    "THEN 'codex' END"
                )
                agent_pid_column = "agent_pid" if "agent_pid" in diagnostic_columns else "codex_pid"
                agent_session_column = (
                    "agent_session_id" if "agent_session_id" in diagnostic_columns else "NULL"
                )
                diagnostics = tuple({"id": row["id"], "record_kind": "handoff_diagnostic", **dict(row)} for row in database.execute(
                    f"""
                    SELECT id, step_index, attempt, occurred_at, stage, result, process_id,
                           {agent_harness_column} AS agent_harness,
                           {agent_pid_column} AS agent_pid, {agent_pid_column} AS codex_pid,
                           {agent_session_column} AS agent_session_id, exit_code, lock_path
                    FROM run_diagnostic WHERE run_id = ? ORDER BY occurred_at, id
                    """,
                    (run_id,),
                ))
            elif "record_kind" in worklog_columns:
                agent_harness_column = (
                    "diagnostic_agent_harness"
                    if "diagnostic_agent_harness" in worklog_columns
                    else "CASE WHEN diagnostic_stage IN ('codex_started', 'codex_exit') "
                    "OR diagnostic_codex_pid IS NOT NULL THEN 'codex' END"
                )
                agent_pid_column = (
                    "diagnostic_agent_pid"
                    if "diagnostic_agent_pid" in worklog_columns else "diagnostic_codex_pid"
                )
                agent_session_column = (
                    "diagnostic_agent_session_id"
                    if "diagnostic_agent_session_id" in worklog_columns else "NULL"
                )
                diagnostics = tuple(dict(row) for row in database.execute(
                    f"""
                    SELECT id, record_kind, changed_at AS occurred_at, step_index, attempt,
                           diagnostic_stage AS stage, diagnostic_result AS result,
                           diagnostic_process_id AS process_id,
                           {agent_harness_column} AS agent_harness,
                           {agent_pid_column} AS agent_pid, {agent_pid_column} AS codex_pid,
                           {agent_session_column} AS agent_session_id,
                           diagnostic_exit_code AS exit_code, diagnostic_lock_path AS lock_path
                    FROM worklog
                    WHERE run_id = ? AND record_kind = 'handoff_diagnostic'
                    ORDER BY changed_at, id
                    """,
                    (run_id,),
                ))
            accepted_items = ()
            if "record_kind" in worklog_columns:
                accepted_items = tuple(dict(row) for row in database.execute(
                    """
                    SELECT id, record_kind, changed_at, step_index, item_type, item_key, item_direction
                    FROM worklog
                    WHERE run_id = ? AND record_kind = 'accepted_item'
                    ORDER BY changed_at, id
                    """,
                    (run_id,),
                ))
            return RunHistory(
                dict(run_row), settings_saved, steps, False, handoff, diagnostics, accepted_items,
            )
        finally:
            database.execute("ROLLBACK")


if __name__ == "__main__":
    apply_migrations()
