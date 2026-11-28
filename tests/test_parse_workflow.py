import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class ParseWorkflowTests(unittest.TestCase):
    def run_parser(self, contents):
        script = Path(__file__).resolve().parents[1] / "scripts" / "parse_workflow.py"
        with TemporaryDirectory() as directory:
            workflow_file = Path(directory) / "workflow.toml"
            workflow_file.write_text(contents, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(script), str(workflow_file)],
                capture_output=True,
                text=True,
            )

    def test_parser_preserves_step_order(self):
        result = self.run_parser('steps = ["run_tests", "review_code"]')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["run_tests", "review_code"])

    def test_parser_rejects_missing_or_invalid_steps(self):
        for contents in ('name = "review"', 'steps = "review_code"', 'steps = ["review_code", 2]'):
            with self.subTest(contents=contents):
                result = self.run_parser(contents)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("steps must be an array of strings", result.stderr)

    def test_parser_reports_invalid_toml(self):
        result = self.run_parser('steps = ["review_code"')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("workflow.toml", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
