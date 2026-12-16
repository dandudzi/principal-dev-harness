import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class RunHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        project = Path(__file__).resolve().parents[1]
        shutil.copytree(project / "scripts", self.root / "scripts")
        shutil.copy2(project / "harness", self.root / "harness")
        shutil.copy2(project / "pyproject.toml", self.root / "pyproject.toml")
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        self.database_path = self.root / ".harness" / "db.sqlite3"
        self.setup_command = [sys.executable, "scripts/setup.py"]
        self.history_command = ["./harness", "history"]

    def apply_current_migrations(self):
        subprocess.run(self.setup_command, cwd=self.root, check=True)

    def apply_version_two_migrations(self):
        self.database_path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            for version in (1, 2):
                migration = self.root / "scripts" / "migrations" / f"{version:04d}_migration.sql"
                database.executescript(migration.read_text(encoding="utf-8"))
            database.execute("PRAGMA user_version = 2")

    def apply_version_three_migrations(self):
        self.apply_version_two_migrations()
        migration = self.root / 'scripts' / 'migrations' / '0003_migration.sql'
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            database.executescript(migration.read_text(encoding='utf-8'))
            database.execute('PRAGMA user_version = 3')

    def run_history(self, run_id):
        return subprocess.run(
            [*self.history_command, run_id],
            cwd=self.root,
            capture_output=True,
            text=True,
        )

    def test_history_shows_the_harness_version_and_reads_unversioned_runs(self):
        self.apply_current_migrations()
        with (self.root / "pyproject.toml").open("rb") as metadata:
            version = tomllib.load(metadata)["project"]["version"]
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            database.executemany(
                """
                INSERT INTO workflow_run (
                    run_id, config_path, config_hash, step_count, started_at,
                    finished_at, status, harness_version
                )
                VALUES (?, 'workflow.yml', 'hash', 0, 'start', 'end', 'succeeded', ?)
                """,
                [("current", version), ("legacy", None)],
            )
        for run_id, expected in (("current", version), ("legacy", "unknown")):
            with self.subTest(run_id=run_id):
                result = self.run_history(run_id)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"Harness version: {expected}", result.stdout)

    def test_history_shows_run_and_step_observations_in_execution_order(self):
        self.apply_current_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            first_step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('collect', 'workflow.yml')"
            )
            second_step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('publish', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, finished_at, status)
                VALUES ('run-42', 'workflow.yml', 'config-hash-42', 2,
                        '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 'succeeded')
                """
            )
            database.execute(
                """
                INSERT INTO workflow_run_state
                (run_id, checkout_path, working_directory, cli_settings, completed_steps)
                VALUES ('retry-run', ?, ?, '{"credential": "secret"}', 1)
                """,
                (str(self.root), str(self.root)),
            )
            database.execute(
                """
                INSERT INTO workflow_step_session (run_id, step_index, provider, session_id)
                VALUES ('retry-run', 1, 'agent', 'private')
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash, attempt)
                VALUES ('run-42', ?, 'running', '2026-01-01T00:00:00Z', 1, '1', 'config-hash-42', 1)
                """,
                (first_step.lastrowid,),
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, previous_status, status, changed_at, step_index, step_version,
                 config_hash, duration_ns, inputs, outputs, attempt)
                VALUES ('run-42', ?, 'running', 'succeeded', '2026-01-01T00:00:02Z', 1, '1',
                        'config-hash-42', 2000000000, '{\"source\": \"brief.md\"}',
                        '{\"summary\": \"summary.md\"}', 1)
                """,
                (first_step.lastrowid,),
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash, attempt)
                VALUES ('run-42', ?, 'running', '2026-01-01T00:00:03Z', 2, '3', 'config-hash-42', 1)
                """,
                (second_step.lastrowid,),
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, previous_status, status, changed_at, step_index, step_version,
                 config_hash, duration_ns, inputs, outputs, attempt)
                VALUES ('run-42', ?, 'running', 'succeeded', '2026-01-01T00:00:05Z', 2, '3',
                        'config-hash-42', 2000000000, '{\"channel\": \"docs\"}',
                        '{\"url\": \"https://example.test/result\"}', 1)
                """,
                (second_step.lastrowid,),
            )

        result = self.run_history("run-42")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run-42", result.stdout)
        self.assertIn("succeeded", result.stdout.lower())
        self.assertIn("config-hash-42", result.stdout)
        self.assertIn("collect", result.stdout)
        self.assertIn("publish", result.stdout)
        self.assertLess(result.stdout.index("collect"), result.stdout.index("publish"))
        for value in (
            "1",
            "2",
            "3",
            "2.000 s",
            "brief.md",
            "summary.md",
            "docs",
            "https://example.test/result",
        ):
            self.assertIn(value, result.stdout)

    def test_history_identifies_a_settings_only_run_in_a_version_two_database(self):
        self.apply_version_two_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            database.execute(
                """
                INSERT INTO run_settings (run_id, settings)
                VALUES ('settings-only', '{\"work-name\": \"review\", \"issue-key\": \"ABC-123\"}')
                """
            )

        result = self.run_history("settings-only")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("settings-only", result.stdout)
        self.assertIn("settings-only run", result.stdout)
        self.assertIn("settings_saved", result.stdout)
        self.assertIn("Settings: saved", result.stdout)
        self.assertNotIn("work-name", result.stdout)
        self.assertNotIn("review", result.stdout)
        self.assertNotIn("issue-key", result.stdout)
        self.assertNotIn("ABC-123", result.stdout)

    def test_history_reports_last_recorded_status_for_an_abrupt_run(self):
        self.apply_current_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('long-step', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
                VALUES ('abrupt-run', 'workflow.yml', 'abrupt-hash', 1,
                        '2026-01-01T00:00:00Z', 'running')
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash, attempt)
                VALUES ('abrupt-run', ?, 'running', '2026-01-01T00:00:00Z', 1, '1', 'abrupt-hash', 1)
                """,
                (step.lastrowid,),
            )

        result = self.run_history("abrupt-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("abrupt-run", result.stdout)
        self.assertIn("long-step", result.stdout)
        self.assertIn("running", result.stdout.lower())

    def test_history_shows_each_attempt_in_order_without_sensitive_values(self):
        self.apply_current_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('retry', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, finished_at, status)
                VALUES ('retry-run', 'workflow.yml', 'hash', 1, '2026-01-01T00:00:00Z',
                        '2026-01-01T00:00:03Z', 'succeeded')
                """
            )
            for attempt, status, previous, duration in (
                (1, 'running', None, None),
                (1, 'interrupted', 'running', None),
                (2, 'running', None, None),
                (2, 'succeeded', 'running', 1_000_000_000),
            ):
                database.execute(
                    """
                    INSERT INTO worklog
                    (run_id, step_id, previous_status, status, changed_at, step_index, step_version,
                     config_hash, duration_ns, attempt)
                    VALUES ('retry-run', ?, ?, ?, '2026-01-01T00:00:00Z', 1, '1', 'hash', ?, ?)
                    """,
                    (step.lastrowid, previous, status, duration, attempt),
                )

        result = self.run_history('retry-run')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(result.stdout.index('attempt 1'), result.stdout.index('attempt 2'))
        self.assertIn('interrupted', result.stdout)
        self.assertIn('1.000 s', result.stdout)
        self.assertNotIn('secret', result.stdout)
        self.assertNotIn('private', result.stdout)

    def test_history_shows_agent_harness_and_opencode_sessions_by_attempt(self):
        self.apply_current_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, status)
                VALUES ('agent-run', 'workflow.yml', 'hash', 1, '2026-01-01T00:00:00Z', 'running')
                """
            )
            database.executemany(
                """
                INSERT INTO worklog
                (run_id, changed_at, step_index, attempt, record_kind, diagnostic_stage,
                 diagnostic_result, diagnostic_process_id, diagnostic_agent_harness,
                 diagnostic_agent_session_id)
                VALUES ('agent-run', ?, 1, ?, 'handoff_diagnostic', 'agent_session_created',
                        'created', 10, 'opencode', ?)
                """,
                [
                    ('2026-01-01T00:00:01Z', 1, 'session-one'),
                    ('2026-01-01T00:00:02Z', 2, 'session-two'),
                ],
            )

        result = self.run_history('agent-run')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('OpenCode session created: session-one.', result.stdout)
        self.assertIn('OpenCode session created: session-two.', result.stdout)
        self.assertLess(result.stdout.index('session-one'), result.stdout.index('session-two'))

    def test_history_reports_unknown_run_and_keeps_a_missing_database_absent(self):
        self.apply_current_migrations()

        unknown = self.run_history("not-a-run")

        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("not-a-run", unknown.stderr)
        self.assertIn("unknown", unknown.stderr.lower())

        self.database_path.unlink()
        missing = self.run_history("not-a-run")

        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("database", missing.stderr.lower())
        self.assertFalse(self.database_path.exists())

    def test_history_reads_a_version_two_database_without_applying_migrations(self):
        self.apply_version_two_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('legacy-step', 'workflow.yml')"
            )
            event = database.execute(
                """
                INSERT INTO event (type, name, payload, occurred_at)
                VALUES ('DomainEvent', 'legacy_event', '{}', '2026-01-01T00:00:00Z')
                """
            )
            database.execute(
                """
                INSERT INTO worklog (run_id, step_id, origin_id, status, changed_at)
                VALUES ('legacy-run', ?, ?, 'succeeded', '2026-01-01T00:00:00Z')
                """,
                (step.lastrowid, event.lastrowid),
            )

        result = self.run_history("legacy-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("legacy-run", result.stdout)
        self.assertIn("legacy-step", result.stdout)
        self.assertIn("succeeded", result.stdout.lower())
        with closing(sqlite3.connect(self.database_path)) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            workflow_run = database.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'workflow_run'"
            ).fetchone()
        self.assertEqual(version, (2,))
        self.assertIsNone(workflow_run)

    def test_history_reads_a_version_three_database_without_applying_migrations(self):
        self.apply_version_three_migrations()
        with closing(sqlite3.connect(self.database_path, autocommit=True)) as database:
            step = database.execute(
                "INSERT INTO step (name, config_path) VALUES ('legacy-step', 'workflow.yml')"
            )
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, finished_at, status)
                VALUES ('legacy-v3', 'workflow.yml', 'hash', 1, '2026-01-01T00:00:00Z',
                        '2026-01-01T00:00:01Z', 'succeeded')
                """
            )
            database.execute(
                """
                INSERT INTO worklog
                (run_id, step_id, status, changed_at, step_index, step_version, config_hash)
                VALUES ('legacy-v3', ?, 'succeeded', '2026-01-01T00:00:01Z', 1, '1', 'hash')
                """,
                (step.lastrowid,),
            )

        result = self.run_history('legacy-v3')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('legacy-step', result.stdout)
        with closing(sqlite3.connect(self.database_path)) as database:
            version = database.execute('PRAGMA user_version').fetchone()
            state = database.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'workflow_run_state'"
            ).fetchone()
        self.assertEqual(version, (3,))
        self.assertIsNone(state)
