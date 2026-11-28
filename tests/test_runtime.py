import sqlite3
import tomllib
import unittest
from contextlib import closing


class RuntimeTests(unittest.TestCase):
    def test_tomllib_parses_toml(self):
        self.assertEqual(tomllib.loads("enabled = true"), {"enabled": True})

    def test_sqlite3_runs_query(self):
        with closing(sqlite3.connect(":memory:")) as database:
            result = database.execute("SELECT 1").fetchone()

        self.assertEqual(result, (1,))
