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
            workflow_file = Path(directory) / "workflow.yml"
            workflow_file.write_text(contents, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(script), str(workflow_file)],
                capture_output=True,
                text=True,
            )

    def test_parser_preserves_step_order(self):
        result = self.run_parser(
            """\
settings: {}
workflow_validation: {type: workflow_validation}
problem_definition:
  agent: default
  harness: codex
  skills: [grilling]
  input:
    - file: {name: articulated_problem.md}
  output:
    - file: {name: problem_definition.md}
review:
  agent: default
steps:
  - $workflow_validation
  - $problem_definition
  - $review
"""
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        workflow = json.loads(result.stdout)
        self.assertEqual(
            workflow["steps"], ["$workflow_validation", "$problem_definition", "$review"]
        )
        self.assertEqual(workflow["workflow_validation"], {"type": "workflow_validation"})
        self.assertEqual(
            workflow["problem_definition"],
            {
                "agent": "default",
                "harness": "codex",
                "skills": ["grilling"],
                "input": [{"file": {"name": "articulated_problem.md"}}],
                "output": [{"file": {"name": "problem_definition.md"}}],
            },
        )

    def test_parser_rejects_missing_or_invalid_steps(self):
        for contents in ("name: review", "steps: review", "steps: [review]", "steps: [{plain: 2}]"):
            with self.subTest(contents=contents):
                result = self.run_parser(f"settings: {{}}\n{contents}")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("steps", result.stderr)

    def test_parser_reports_missing_settings_when_steps_are_valid(self):
        result = self.run_parser("steps: [$review]\nreview: {}")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing settings", result.stderr)

    def test_parser_requires_settings_mapping(self):
        result = self.run_parser("settings: {}\nsteps: []")
        self.assertEqual(result.returncode, 0, result.stderr)

        for settings in ("null", "review", "[]"):
            with self.subTest(settings=settings):
                result = self.run_parser(f"settings: {settings}\nsteps: []")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("settings must be a mapping", result.stderr)

    def test_parser_reports_invalid_yaml(self):
        result = self.run_parser("steps: [review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("workflow.yml", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
