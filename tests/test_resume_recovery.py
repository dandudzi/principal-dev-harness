import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing

from test_workflow import PROBE_STEP, WORK_SETTINGS, WorkflowTestCase


UNCOMMITTED_WRITE = """\
import sqlite3
import time
from pathlib import Path

database = sqlite3.connect(".harness/db.sqlite3", autocommit=True)
database.execute("PRAGMA cache_size = 5")
database.execute("BEGIN IMMEDIATE")
database.execute("UPDATE rollback_probe SET data = replace(data, 'a', 'b')")
Path("write-in-progress").touch()
time.sleep(30)
"""

CONTEXT_FILE_STEP = """\
import time
from pathlib import Path

from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        directory = Path(context.settings["dir"])
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "context.txt"
        if not path.exists():
            path.write_text("saved context", encoding="utf-8")
            (directory / "started").touch()
            time.sleep(30)
        return context
"""


class ResumeRecoveryTests(WorkflowTestCase):
    def test_resume_reuses_context_after_interrupt_or_kill_and_preserves_attempts(self):
        (self.root / "scripts" / "write_context.py").write_text(CONTEXT_FILE_STEP, encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + """\
write: {type: plain, script_path: scripts/write_context.py}
steps: [$work_settings, $write]
""")
        for stop_signal, exit_code, duration_missing in (
            (signal.SIGINT, 130, 0),
            (signal.SIGKILL, -signal.SIGKILL, 1),
        ):
            with self.subTest(stop_signal=stop_signal):
                directory = self.root / ".plans" / stop_signal.name
                with subprocess.Popen(
                    [sys.executable, "scripts/main.py", "--set", f"work-name={stop_signal.name}"],
                    cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as runner:
                    try:
                        self.wait_for_file(directory / "started", runner)
                        runner.send_signal(stop_signal)
                        stdout, stderr = runner.communicate(timeout=5)
                    finally:
                        if runner.poll() is None:
                            runner.kill()
                            runner.communicate(timeout=5)
                self.assertEqual(runner.returncode, exit_code, stderr)
                run_id = stdout.strip()
                path = directory / "context.txt"
                original_write = path.stat().st_mtime_ns

                resumed = self.run_script(run_id, script="resume_workflow")

                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                self.assertIn("[2/2] write started", resumed.stderr)
                self.assertNotIn("[1/2] work_settings started", resumed.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), "saved context")
                self.assertEqual(path.stat().st_mtime_ns, original_write)
                self.assertEqual(
                    self.database_rows(
                        """SELECT attempt, status, duration_ns IS NULL FROM worklog
                           WHERE run_id = ? AND step_index = 2 AND status != 'running'
                           ORDER BY id""",
                        (run_id,),
                    ),
                    [(1, "interrupted", duration_missing), (2, "succeeded", 0)],
                )

    def test_resume_uses_the_same_position_after_a_process_exits_before_starting_a_retry(self):
        started = self.run_workflow("""\
settings: {}
first: {type: plain, script_path: scripts/probe.py, label: first}
retry: {type: plain, script_path: scripts/observing.py, label: retry, failure: stop}
steps: [$first, $retry]
""")
        self.assertEqual(started.returncode, 1, started.stderr)
        ((run_id,),) = self.database_rows("SELECT run_id FROM workflow_run")
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("""\
                CREATE TRIGGER reject_retry BEFORE INSERT ON worklog
                WHEN NEW.step_index = 2 AND NEW.status = 'running'
                BEGIN SELECT RAISE(FAIL, 'start blocked'); END
                """)

        rejected = self.run_script(run_id, script="resume_workflow")

        self.assertEqual(rejected.returncode, 1)
        self.assertIn("Could not save workflow progress (step start).", rejected.stderr)
        self.assertEqual(self.database_rows("SELECT status FROM workflow_run"), [("running",)])
        self.assertEqual(
            self.database_rows("SELECT DISTINCT attempt FROM worklog WHERE step_index = 2"), [(1,)]
        )
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("DROP TRIGGER reject_retry")
        (self.root / "scripts" / "observing.py").write_text(PROBE_STEP, encoding="utf-8")

        resumed = self.run_script(run_id, script="resume_workflow")

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertNotIn("[1/2]", resumed.stderr)
        self.assertIn("[2/2] retry started", resumed.stderr)
        self.assertEqual(
            self.database_rows(
                """SELECT step_index, attempt, status FROM worklog
                   WHERE status != 'running' ORDER BY id"""
            ),
            [(1, 1, "succeeded"), (2, 1, "failed"), (2, 2, "succeeded")],
        )

    def test_resume_recovers_the_last_commit_after_a_process_dies_during_a_write(self):
        started = self.run_workflow("settings: {}\nsteps: []\n")
        self.assertEqual(started.returncode, 0, started.stderr)
        ((run_id,),) = self.database_rows("SELECT run_id FROM workflow_run")
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("UPDATE workflow_run SET status = 'running', finished_at = NULL")
            database.execute("CREATE TABLE rollback_probe (data TEXT)")
            database.executemany("INSERT INTO rollback_probe VALUES (?)", [("a" * 8000,)] * 60)

        with subprocess.Popen(
            [sys.executable, "-c", UNCOMMITTED_WRITE],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as writer:
            try:
                self.wait_for_file(self.root / "write-in-progress", writer)
            finally:
                if writer.poll() is None:
                    writer.kill()
                writer.communicate(timeout=5)

        self.assertTrue(self.database.with_suffix(".sqlite3-journal").is_file())
        resumed = self.run_script(run_id, script="resume_workflow")

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.database_rows("SELECT status FROM workflow_run"), [("succeeded",)])
        self.assertEqual(self.database_rows("SELECT DISTINCT data FROM rollback_probe"), [("a" * 8000,)])


if __name__ == "__main__":
    unittest.main()
