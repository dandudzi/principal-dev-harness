import fcntl
import sqlite3
import tomllib
from contextlib import closing
from hashlib import sha256

from test_workflow import PROBE_STEP, PROJECT, WorkflowTestCase


VERSION = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


class ListSessionTests(WorkflowTestCase):
    def prepare_history(self):
        self.write_workflow("settings: {}\nsteps: []\n")
        self.workflow = self.root / "workflow.yml"
        self.config_hash = sha256(self.workflow.read_bytes()).hexdigest()
        result = self.run_script(script="setup")
        self.assertEqual(result.returncode, 0, result.stderr)

    def add_run(self, run_id, day, *, version=VERSION, status="interrupted", config_hash=None):
        started = f"2026-12-{day:02d}T12:00:00+00:00"
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute(
                "INSERT INTO workflow_run VALUES (?, ?, ?, 0, ?, ?, ?, ?)",
                (run_id, str(self.workflow), config_hash or self.config_hash, started,
                 None if status == "running" else started, status, version),
            )
            database.execute(
                "INSERT INTO workflow_run_state VALUES (?, ?, ?, '{}', 0)",
                (run_id, str(self.root.resolve()), str(self.root.resolve())),
            )

    def test_lists_ten_resumable_runs_in_order_of_last_activity(self):
        self.prepare_history()
        for day in range(1, 13):
            self.add_run(f"saved-{day:02d}", day)
        self.add_run("newer-version", 25, version="99.9.9")
        self.add_run("legacy-version", 24, version=None)
        self.add_run("complete-run", 23, status="succeeded")
        self.add_run("changed-workflow", 22, config_hash="different hash")

        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("INSERT INTO run_settings (run_id, settings) VALUES ('saved-01', '{\"work-name\":\"Design review\"}')")
            database.execute("INSERT INTO step (name, config_path) VALUES ('record', 'workflow.yml')")
            database.execute("""
                INSERT INTO worklog (run_id, step_id, status, changed_at)
                VALUES ('saved-01', last_insert_rowid(), 'interrupted', '2026-12-20T12:00:00+00:00')
            """)
        before = self.database.read_bytes()

        result = self.run_script("list", "session", script="cli")

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 11)
        self.assertIn("2026-12-20T12:00:00+00:00", lines[1])
        self.assertIn("Design review", lines[1])
        self.assertIn("0/0", lines[1])
        self.assertEqual([line.split()[1] for line in lines[1:]], ["saved-01", *(
            f"saved-{day:02d}" for day in range(12, 3, -1)
        )])
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(list(self.database.parent.iterdir()), [self.database])

    def test_skips_live_runs_but_includes_an_abandoned_running_run(self):
        self.prepare_history()
        self.add_run("active-run", 3, status="running")
        self.add_run("active-codex", 2, status="running")
        self.add_run("abandoned-run", 1, status="running")
        locks = self.database.with_name(".db.sqlite3.locks")
        locks.mkdir()
        run_lock = locks / sha256(b"active-run").hexdigest()
        codex_lock = locks / f"interactive-{sha256(b'active-codex').hexdigest()}"

        with run_lock.open("wb") as run, codex_lock.open("wb") as codex:
            fcntl.lockf(run, fcntl.LOCK_EX)
            fcntl.flock(codex, fcntl.LOCK_EX)
            result = self.run_script("list", "session", script="cli")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("abandoned-run", result.stdout)
        self.assertNotIn("active-run", result.stdout)
        self.assertNotIn("active-codex", result.stdout)
        self.assertEqual(set(locks.iterdir()), {run_lock, codex_lock})

    def test_no_database_reports_no_sessions_without_creating_state(self):
        result = self.run_script("list", "session", script="cli")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No resumable", result.stdout)
        self.assertFalse(self.database.parent.exists())

    def test_skips_missing_scripts_without_loading_custom_steps(self):
        self.prepare_history()
        self.write_workflow("""\
settings: {}
review: {type: plain, script_path: scripts/review.py}
steps: [$review]
""")
        self.config_hash = sha256(self.workflow.read_bytes()).hexdigest()
        self.add_run("saved-review", 1)
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("UPDATE workflow_run SET step_count = 1")

        result = self.run_script("list", "session", script="cli")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No resumable", result.stdout)

        (self.root / "scripts" / "review.py").write_text(
            "from pathlib import Path\nPath('step-loaded').touch()\n" + PROBE_STEP,
            encoding="utf-8",
        )
        result = self.run_script("list", "session", script="cli")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("saved-review", result.stdout)
        self.assertFalse((self.root / "step-loaded").exists())

    def test_omits_a_run_with_an_invalid_shared_agent_reference(self):
        self.prepare_history()
        self.write_workflow("""\
settings:
  dir: ./.plans/review
  agents:
    - agent: {name: writer, harness: codex}
articulate_problem:
  type: interactive
  agent: missing
  initial_prompt: Write the requested problem definition.
  output:
    - file: {name: problem_definition.md}
steps: [$articulate_problem]
""")
        self.config_hash = sha256(self.workflow.read_bytes()).hexdigest()
        self.add_run("invalid-agent", 1)
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("UPDATE workflow_run SET step_count = 1 WHERE run_id = 'invalid-agent'")
        before = self.database.read_bytes()

        result = self.run_script("list", "session", script="cli")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No resumable", result.stdout)
        self.assertNotIn("invalid-agent", result.stdout)
        self.assertEqual(self.database.read_bytes(), before)
