import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        shutil.copytree(scripts, self.root / "scripts")
        self.migrations = self.root / "scripts" / "migrations"
        self.migrations.mkdir(exist_ok=True)
        self.database_path = self.root / ".harness" / "db.sqlite3"
        self.command = [sys.executable, "scripts/setup.py"]

    def test_setup_applies_migrations_in_numeric_order_once(self):
        (self.migrations / "0010_migration.sql").write_text(
            "INSERT INTO migration_probe VALUES (10);", encoding="utf-8"
        )
        (self.migrations / "0009_migration.sql").write_text(
            "CREATE TABLE migration_probe (version INTEGER);", encoding="utf-8"
        )

        subprocess.run(self.command, cwd=self.root, check=True)
        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(self.database_path)) as database:
            rows = database.execute("SELECT version FROM migration_probe").fetchall()
        self.assertEqual(rows, [(10,)])

    def test_failed_migration_rolls_back_pending_changes(self):
        subprocess.run(self.command, cwd=self.root, check=True)
        with closing(sqlite3.connect(self.database_path)) as database:
            (applied_version,) = database.execute("PRAGMA user_version").fetchone()
        (self.migrations / f"{applied_version + 1:04d}_migration.sql").write_text(
            "CREATE TABLE migration_probe (version INTEGER);", encoding="utf-8"
        )
        (self.migrations / f"{applied_version + 2:04d}_migration.sql").write_text(
            "INSERT INTO missing_table VALUES (3);", encoding="utf-8"
        )

        result = subprocess.run(self.command, cwd=self.root, capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no such table: missing_table", result.stderr)
        with closing(sqlite3.connect(self.database_path)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            probe = database.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'migration_probe'"
            ).fetchone()
        self.assertEqual(version, (applied_version,))
        self.assertIsNone(probe)

    def migrate_to_version_two(self):
        database_path = self.database_path
        database_path.parent.mkdir()
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            database.execute("PRAGMA foreign_keys = ON")
            for version in (1, 2):
                migration = self.migrations / f"{version:04d}_migration.sql"
                database.executescript(migration.read_text(encoding="utf-8"))
            database.execute("PRAGMA user_version = 2")
        return database_path

    def test_migration_upgrades_version_two_and_preserves_existing_history(self):
        database_path = self.migrate_to_version_two()
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            step = database.execute(
                """
                INSERT INTO step (name, config_path, last_used_version, config_hash)
                VALUES ('review', 'workflow.yml', '4', 'old-hash')
                """
            )
            event = database.execute(
                """
                INSERT INTO event (type, name, payload, occurred_at)
                VALUES ('DomainEvent', 'review_finished', '{}', '2026-01-01T00:00:00Z')
                """
            )
            database.execute(
                """
                INSERT INTO worklog (id, run_id, step_id, origin_id, previous_status, status, changed_at)
                VALUES (37, 'legacy-run', ?, ?, 'running', 'succeeded', '2026-01-01T00:01:00Z')
                """,
                (step.lastrowid, event.lastrowid),
            )
            database.execute(
                "INSERT INTO run_settings (run_id, settings) VALUES ('legacy-run', '{\"work\": \"review\"}')"
            )

        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(database_path)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            settings = database.execute(
                "SELECT run_id, settings FROM run_settings"
            ).fetchall()
            steps = database.execute(
                "SELECT name, last_used_version, config_hash FROM step"
            ).fetchall()
            worklog = database.execute(
                """
                SELECT worklog.id, worklog.run_id, worklog.previous_status, worklog.status, event.name
                FROM worklog JOIN event ON event.id = worklog.origin_id
                """
            ).fetchall()

        self.assertEqual(version, (9,))
        self.assertEqual(settings, [("legacy-run", '{"work": "review"}')])
        self.assertEqual(steps, [("review", "4", "old-hash")])
        self.assertEqual(
            worklog,
            [(37, "legacy-run", "running", "succeeded", "review_finished")],
        )

    def test_migration_allows_interrupted_runner_status_without_message_origin(self):
        database_path = self.migrate_to_version_two()
        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('review', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
                VALUES ('run-1', 'workflow.yml', 'hash-1', 1, '2026-01-01T00:00:00Z', 'running')
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, origin_id, status, changed_at, step_index, step_version, config_hash,
                 attempt)
                VALUES ('run-1', ?, NULL, 'running', '2026-01-01T00:00:00Z', 1, '1', 'hash-1', 1)
                """,
                (step.lastrowid,),
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, origin_id, previous_status, status, changed_at, step_index,
                 step_version, config_hash, duration_ns, error_category, attempt)
                VALUES ('run-1', ?, NULL, 'running', 'interrupted', '2026-01-01T00:00:01Z', 1,
                        '1', 'hash-1', 42, 'interrupted', 1)
                """,
                (step.lastrowid,),
            )

            rows = database.execute(
                "SELECT origin_id, previous_status, status, duration_ns FROM worklog ORDER BY id"
            ).fetchall()

        self.assertEqual(
            rows,
            [(None, None, "running", None), (None, "running", "interrupted", 42)],
        )

    def test_migration_from_version_three_preserves_runs_and_backfills_runner_attempts(self):
        database_path = self.migrate_to_version_two()
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            migration = self.migrations / "0003_migration.sql"
            database.executescript(migration.read_text(encoding="utf-8"))
            database.execute("PRAGMA user_version = 3")
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('review', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
                VALUES ('run-1', 'workflow.yml', 'hash-1', 1, '2026-01-01T00:00:00Z', 'running')
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash)
                VALUES ('run-1', ?, 'running', '2026-01-01T00:00:00Z', 1, '1', 'hash-1')
                """,
                (step.lastrowid,),
            )

        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(database_path)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            runs = database.execute("SELECT run_id, status FROM workflow_run").fetchall()
            attempts = database.execute(
                "SELECT attempt FROM worklog WHERE origin_id IS NULL"
            ).fetchall()

        self.assertEqual(version, (9,))
        self.assertEqual(runs, [("run-1", "running")])
        self.assertEqual(attempts, [(1,)])

    def test_migration_from_version_four_preserves_attempts_and_adds_one_handoff_per_run(self):
        database_path = self.migrate_to_version_two()
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            for version in (3, 4):
                migration = self.migrations / f"{version:04d}_migration.sql"
                database.executescript(migration.read_text(encoding="utf-8"))
            database.execute("PRAGMA user_version = 4")
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('review', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
                VALUES ('v4-run', 'workflow.yml', 'hash', 1, '2026-01-01T00:00:00Z', 'running')
                """
            )
            database.execute(
                """
                INSERT INTO workflow_run_state
                (run_id, checkout_path, working_directory, cli_settings, completed_steps)
                VALUES ('v4-run', '/checkout', '/checkout', '{}', 0)
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash, attempt)
                VALUES ('v4-run', ?, 'running', '2026-01-01T00:00:00Z', 1, '1', 'hash', 1)
                """,
                (step.lastrowid,),
            )

        subprocess.run(self.command, cwd=self.root, check=True)
        history = subprocess.run(
            [sys.executable, "scripts/run_history.py", "v4-run"],
            cwd=self.root, capture_output=True, text=True, check=True,
        )
        self.assertIn("review version 1: running", history.stdout)

        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            preserved = database.execute(
                "SELECT run_id, step_index, attempt, status FROM worklog"
            ).fetchall()
            database.execute(
                """
                INSERT INTO workflow_interactive_handoff
                (run_id, step_index, attempt, launch_id, phase)
                VALUES ('v4-run', 1, 1, 'launch-1', 'ready')
                """
            )
            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(
                    """
                    INSERT INTO workflow_interactive_handoff
                    (run_id, step_index, attempt, launch_id, phase)
                    VALUES ('v4-run', 1, 1, 'launch-2', 'ready')
                    """
                )

        self.assertEqual(version, (9,))
        self.assertEqual(preserved, [("v4-run", 1, 1, "running")])

    def test_next_migration_preserves_old_history_with_an_unknown_harness_version(self):
        database_path = self.migrate_to_version_two()
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            for version in (3, 4, 5):
                migration = self.migrations / f"{version:04d}_migration.sql"
                database.executescript(migration.read_text(encoding="utf-8"))
            database.execute("PRAGMA user_version = 5")
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, finished_at, status)
                VALUES ('old-run', 'workflow.yml', 'old-hash', 0, '2026-01-01T00:00:00Z',
                        '2026-01-01T00:00:01Z', 'succeeded')
                """
            )

        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(database_path)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            history = database.execute(
                "SELECT run_id, config_hash, harness_version FROM workflow_run"
            ).fetchall()
        self.assertEqual(version, (9,))
        self.assertEqual(history, [("old-run", "old-hash", None)])

    def test_newer_database_schema_fails_without_changing_saved_state(self):
        subprocess.run(self.command, cwd=self.root, check=True)
        database_path = self.database_path
        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            database.execute("PRAGMA user_version = 10")
        before = database_path.read_bytes()

        result = subprocess.run(self.command, cwd=self.root, capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("newer", result.stderr.lower())
        self.assertEqual(database_path.read_bytes(), before)

    def test_migration_rejects_duplicate_runner_start_or_terminal_outcome_per_attempt(self):
        database_path = self.migrate_to_version_two()
        subprocess.run(self.command, cwd=self.root, check=True)

        with closing(sqlite3.connect(database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('review', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO worklog (run_id, step_id, status, changed_at, step_index, attempt)
                VALUES ('run-1', ?, 'running', '2026-01-01T00:00:00Z', 1, 1)
                """,
                (step.lastrowid,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(
                    """
                    INSERT INTO worklog (run_id, step_id, status, changed_at, step_index, attempt)
                    VALUES ('run-1', ?, 'running', '2026-01-01T00:00:01Z', 1, 1)
                    """,
                    (step.lastrowid,),
                )

            database.execute(
                """
                INSERT INTO worklog (run_id, step_id, previous_status, status, changed_at, step_index, attempt)
                VALUES ('run-1', ?, 'running', 'succeeded', '2026-01-01T00:00:02Z', 1, 1)
                """,
                (step.lastrowid,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(
                    """
                    INSERT INTO worklog (run_id, step_id, previous_status, status, changed_at, step_index, attempt)
                    VALUES ('run-1', ?, 'running', 'failed', '2026-01-01T00:00:03Z', 1, 1)
                    """,
                    (step.lastrowid,),
                )

            database.execute(
                """
                INSERT INTO worklog (run_id, step_id, status, changed_at, step_index, attempt)
                VALUES ('run-1', ?, 'running', '2026-01-01T00:00:04Z', 1, 2)
                """,
                (step.lastrowid,),
            )
