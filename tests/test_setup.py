import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class SetupTests(unittest.TestCase):
    def test_setup_creates_tables_and_preserves_rows_on_repeat(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(scripts, root / "scripts")
            command = [sys.executable, "scripts/setup.py"]
            subprocess.run(command, cwd=root, check=True)
            database_path = root / ".harness" / "db.sqlite3"

            with closing(sqlite3.connect(database_path, autocommit=True)) as db:
                db.execute("PRAGMA foreign_keys = ON")
                step = db.execute(
                    "INSERT INTO step (name, config_path) VALUES ('review_code', 'workflow.toml')"
                )
                event = db.execute(
                    """
                    INSERT INTO event (type, name, payload, occurred_at)
                    VALUES ('DomainEvent', 'run_started', '{}', '2026-01-01T00:00:00Z')
                    """
                )
                db.execute(
                    """
                    INSERT INTO worklog (run_id, step_id, origin_id, status, changed_at)
                    VALUES ('run-1', ?, ?, 'pending', '2026-01-01T00:00:00Z')
                    """,
                    (step.lastrowid, event.lastrowid),
                )

            subprocess.run(command, cwd=root, check=True)

            with closing(sqlite3.connect(database_path)) as db:
                rows = db.execute(
                    """
                    SELECT step.name, event.name, worklog.status
                    FROM worklog
                    JOIN step ON step.id = worklog.step_id
                    JOIN event ON event.id = worklog.origin_id
                    """
                ).fetchall()
            self.assertEqual(rows, [("review_code", "run_started", "pending")])
