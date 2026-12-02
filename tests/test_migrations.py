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

        with closing(sqlite3.connect(self.root / "db.sqlite3")) as database:
            rows = database.execute("SELECT version FROM migration_probe").fetchall()
        self.assertEqual(rows, [(10,)])

    def test_failed_migration_rolls_back_pending_changes(self):
        subprocess.run(self.command, cwd=self.root, check=True)
        with closing(sqlite3.connect(self.root / "db.sqlite3")) as database:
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
        with closing(sqlite3.connect(self.root / "db.sqlite3")) as database:
            version = database.execute("PRAGMA user_version").fetchone()
            probe = database.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'migration_probe'"
            ).fetchone()
        self.assertEqual(version, (applied_version,))
        self.assertIsNone(probe)
