import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class WorklogStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        project = Path(__file__).resolve().parents[1]
        shutil.copytree(project / "scripts", self.root / "scripts")
        sys.path.insert(0, str(self.root / "scripts"))
        self.addCleanup(sys.path.remove, str(self.root / "scripts"))
        sys.modules.pop("database", None)
        import database

        self.database = database
        self.database.DATABASE_PATH = self.root / ".harness" / "db.sqlite3"
        self.database.apply_migrations()

    def create_run(self, run_id="run-1", step_count=2):
        self.database.create_workflow_run(
            run_id, "workflow.yml", "hash", step_count, "2026-01-01T00:00:00Z",
            harness_version="1.0", checkout_path=str(self.root), working_directory=str(self.root),
            cli_settings={},
        )

    def test_accepted_items_are_keyed_by_run_type_and_key(self):
        self.create_run()
        self.database.record_accepted_items(
            "run-1", 1, "output", (("file", "problem-definition.md"),),
            "2026-01-01T00:00:01Z",
        )
        self.database.record_accepted_items(
            "run-1", 2, "input", (("file", "problem-definition.md"),),
            "2026-01-01T00:00:02Z",
        )

        self.assertEqual(
            self.database.read_accepted_items("run-1"),
            {("file", "problem-definition.md")},
        )
        self.create_run("run-2")
        self.assertEqual(self.database.read_accepted_items("run-2"), set())
        with closing(sqlite3.connect(self.database.DATABASE_PATH)) as connection:
            rows = connection.execute(
                "SELECT record_kind, item_type, item_key, item_direction FROM worklog"
            ).fetchall()
        self.assertEqual(rows, [("accepted_item", "file", "problem-definition.md", "output")])

    def test_approved_rewind_is_atomic_and_counts_only_matching_error(self):
        self.create_run()
        first = self.database.record_step_start("run-1", "first", 1, "2026-01-01T00:00:01Z")
        self.database.record_step_outcome(
            first, status="succeeded", changed_at="2026-01-01T00:00:02Z", duration_ns=1,
            inputs={}, outputs={}, error_category=None, finish_run=False,
        )
        second = self.database.record_step_start("run-1", "second", 2, "2026-01-01T00:00:03Z")
        self.database.record_step_outcome(
            second, status="interrupted", changed_at="2026-01-01T00:00:04Z", duration_ns=1,
            inputs={}, outputs={}, error_category="input_unavailable", finish_run=False,
            retry_from_step_index=1,
        )

        self.assertEqual(self.database.count_workflow_retries("run-1", 2, "input_unavailable"), 1)
        self.assertEqual(self.database.load_resume_state("run-1").completed_steps, 0)
        with closing(sqlite3.connect(self.database.DATABASE_PATH)) as connection:
            progress = connection.execute(
                "SELECT completed_steps FROM workflow_run_state WHERE run_id = 'run-1'"
            ).fetchone()
            rewind = connection.execute(
                "SELECT retry_from_step_index FROM worklog WHERE status = 'interrupted'"
            ).fetchone()
        self.assertEqual(progress, (0,))
        self.assertEqual(rewind, (1,))
        history = subprocess.check_output(
            [sys.executable, "-B", "scripts/run_history.py", "run-1"], cwd=self.root, text=True,
        )
        self.assertIn("Approved retry from step 1.", history)

    def create_schema_seven_database(self):
        database_path = self.database.DATABASE_PATH
        database_path.unlink()
        database_path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(database_path, autocommit=True)) as connection:
            for version in range(1, 8):
                migration = self.root / "scripts" / "migrations" / f"{version:04d}_migration.sql"
                connection.executescript(migration.read_text(encoding="utf-8"))
            connection.execute("PRAGMA user_version = 7")
            connection.execute(
                "INSERT INTO workflow_run (run_id, config_path, config_hash, step_count, started_at, status, harness_version) "
                "VALUES ('old-run', 'workflow.yml', 'hash', 1, 'start', 'running', '1.0')"
            )
            connection.execute(
                "INSERT INTO run_diagnostic (id, run_id, step_index, attempt, occurred_at, stage, result, process_id, codex_pid, exit_code, lock_path) "
                "VALUES (31, 'old-run', 1, 1, '2026-01-01T00:00:01Z', 'codex_exit', 'observed', 20, 21, 0, '/tmp/lock')"
            )
            step_id = connection.execute(
                "INSERT INTO step (name, config_path) VALUES ('prepare', 'workflow.yml')"
            ).lastrowid
            connection.execute(
                """
                INSERT INTO worklog (id, run_id, step_id, status, changed_at, step_index, attempt)
                VALUES (41, 'old-run', ?, 'running', '2026-01-01T00:00:00Z', 1, 1)
                """,
                (step_id,),
            )
        return database_path

    def test_migration_copies_schema_seven_diagnostics_and_removes_old_table(self):
        database_path = self.create_schema_seven_database()
        self.database.apply_migrations()

        with closing(sqlite3.connect(database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()
            row = connection.execute(
                "SELECT id, record_kind, diagnostic_source_id, diagnostic_stage, diagnostic_result, "
                "diagnostic_process_id, diagnostic_agent_harness, diagnostic_agent_pid, "
                "diagnostic_exit_code, diagnostic_lock_path "
                "FROM worklog WHERE record_kind = 'handoff_diagnostic'"
            ).fetchone()
            old_table = connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'run_diagnostic'"
            ).fetchone()
        self.assertEqual(version, (9,))
        self.assertEqual(
            row,
            (42, "handoff_diagnostic", 31, "codex_exit", "observed", 20, "codex", 21, 0, "/tmp/lock"),
        )
        self.assertIsNone(old_table)

    def test_diagnostics_keep_agent_sessions_with_their_attempts(self):
        self.create_run(step_count=1)
        first_attempt = self.database.StepExecution("run-1", 1, 1, "1", "hash", 1)
        second_attempt = self.database.StepExecution("run-1", 1, 1, "1", "hash", 2)

        self.database.record_run_diagnostic(
            "run-1", "agent_session_created", "created", execution=first_attempt,
            agent_harness="opencode", agent_pid=101, agent_session_id="session-one",
        )
        self.database.record_run_diagnostic(
            "run-1", "agent_exit", "observed", execution=first_attempt, exit_code=0,
        )
        self.database.record_run_diagnostic(
            "run-1", "agent_session_created", "created", execution=second_attempt,
            agent_harness="opencode", agent_pid=102, agent_session_id="session-two",
        )
        codex_attempt = self.database.StepExecution("run-1", 1, 1, "1", "hash", 3)
        self.database.record_run_diagnostic(
            "run-1", "codex_started", "started", execution=codex_attempt, codex_pid=103,
        )

        with closing(sqlite3.connect(self.database.DATABASE_PATH)) as connection:
            rows = connection.execute(
                "SELECT attempt, diagnostic_agent_harness, diagnostic_agent_pid, "
                "diagnostic_agent_session_id FROM worklog "
                "WHERE record_kind = 'handoff_diagnostic' ORDER BY id"
            ).fetchall()

        self.assertEqual(
            rows,
            [
                (1, "opencode", 101, "session-one"),
                (1, "opencode", 101, "session-one"),
                (2, "opencode", 102, "session-two"),
                (3, "codex", 103, None),
            ],
        )

    def test_codex_agent_pid_is_saved_to_the_legacy_diagnostic_column(self):
        database_path = self.create_schema_seven_database()
        execution = self.database.StepExecution("old-run", 1, 1, "1", "hash", 1)
        self.database.record_run_diagnostic(
            "old-run", "codex_started", "started", execution=execution,
            agent_harness="codex", agent_pid=123,
        )
        with closing(sqlite3.connect(database_path)) as connection:
            row = connection.execute(
                "SELECT codex_pid FROM run_diagnostic WHERE stage = 'codex_started'"
            ).fetchone()
        self.assertEqual(row, (123,))

    def test_migration_preserves_diagnostic_order_in_history(self):
        database_path = self.create_schema_seven_database()
        with closing(sqlite3.connect(database_path, autocommit=True)) as connection:
            connection.execute(
                """
                INSERT INTO run_diagnostic (id, run_id, step_index, attempt, occurred_at, stage, result, process_id)
                VALUES (20, 'old-run', 1, 1, '2026-01-01T00:00:01.000+00:00',
                        'codex_started', 'started', 20)
                """
            )
            connection.execute(
                """
                INSERT INTO worklog (run_id, step_id, status, changed_at, step_index, attempt)
                SELECT run_id, step_id, 'succeeded', '2026-01-01T00:00:01.100+00:00', step_index, attempt
                FROM worklog WHERE id = 41
                """
            )
        command = [sys.executable, "-B", "scripts/run_history.py", "old-run"]
        before = subprocess.check_output(command, cwd=self.root, text=True)
        self.database.apply_migrations()
        after = subprocess.check_output(command, cwd=self.root, text=True)

        self.assertEqual(before, after)
        expected = ("prepare version -: running", "Codex started.", "Codex exited", "prepare version -: succeeded")
        offsets = [after.index(text) for text in expected]
        self.assertEqual(offsets, sorted(offsets), after)

    def test_failed_migration_rolls_back_the_diagnostic_copy_and_table_drop(self):
        database_path = self.create_schema_seven_database()
        migration = self.root / "scripts" / "migrations" / "0008_migration.sql"
        with migration.open("a", encoding="utf-8") as script:
            script.write("\nSELECT missing_column FROM worklog;\n")

        with self.assertRaises(sqlite3.OperationalError):
            self.database.apply_migrations()

        with closing(sqlite3.connect(database_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (7,))
            self.assertEqual(
                connection.execute("SELECT id, stage, codex_pid FROM run_diagnostic").fetchall(),
                [(31, "codex_exit", 21)],
            )
            self.assertEqual(
                connection.execute("SELECT id, status FROM worklog").fetchall(), [(41, "running")],
            )
