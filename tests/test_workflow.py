import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID


PROJECT = Path(__file__).resolve().parents[1]
WORK_SETTINGS = """\
settings:
  work-name:
    type: mandatory
  dir: ./.plans/{work-name}
  issue-key:
    type: optional
work_settings:
  type: command_line_input
  script_path: scripts/work_settings.py
  input: [work-name, issue-key]
"""
PROBE_STEP = """\
import json
from pathlib import Path

from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        if "message" in config:
            print(config["message"], flush=True)
        with Path("steps.jsonl").open("a", encoding="utf-8") as output:
            print(json.dumps([config["label"], context.run_id, context.settings]), file=output)
        return context
"""


class WorkflowTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        shutil.copytree(PROJECT / "scripts", self.root / "scripts")
        (self.root / "scripts" / "probe.py").write_text(PROBE_STEP, encoding="utf-8")
        self.database = self.root / "db.sqlite3"

    def write_workflow(self, contents, path="workflow.yml"):
        (self.root / path).write_text(contents, encoding="utf-8")

    def run_script(self, *arguments, script="main", answers="", cwd=None):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts" / f"{script}.py"), *arguments],
            cwd=cwd or self.root,
            input=answers,
            capture_output=True,
            text=True,
        )

    def rows(self):
        with closing(sqlite3.connect(self.database)) as database:
            rows = database.execute("SELECT run_id, settings FROM run_settings").fetchall()
        return {run_id: json.loads(settings) for run_id, settings in rows}


class WorkflowValidationTests(WorkflowTestCase):
    def test_standalone_validation_loads_valid_referenced_steps(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script("--set", "work-name=review", script="validate_workflow")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.database.exists())

    def test_validation_rejects_multiple_steps_that_create_the_run(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings, $work_settings]\n")
        result = self.run_script("--set", "work-name=review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run settings are already configured", result.stderr)
        self.assertFalse(self.database.exists())

    def test_validation_reports_invalid_references_and_definitions(self):
        for contents, expected in (
            ("steps: [review]", "review"),
            ("steps: [$review]", "review"),
            ("steps: [$review]\nreview: []", "review"),
        ):
            with self.subTest(contents=contents):
                self.write_workflow(f"settings: {{}}\n{contents}\n")
                result = self.run_script(script="validate_workflow")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse(self.database.exists())

    def test_validation_names_step_with_invalid_type_or_path(self):
        for config, expected in (
            ("{script_path: scripts/probe.py}", "type"),
            ("{type: 2, script_path: scripts/probe.py}", "type"),
            ("{type: plain}", "script_path"),
            ("{type: plain, script_path: scripts/absent.py}", "script_path"),
            ("{type: plain, script_path: 2}", "script_path"),
        ):
            with self.subTest(config=config):
                self.write_workflow(f"settings: {{}}\nsteps: [$review]\nreview: {config}\n")
                result = self.run_script(script="validate_workflow")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("review", result.stderr)
                self.assertIn(expected, result.stderr)

    def test_validation_reports_load_and_interface_errors(self):
        self.write_workflow(
            "settings: {}\nsteps: [$review]\nreview: {type: plain, script_path: scripts/broken.py}\n"
        )
        for code, expected in (
            ("import nonexistent_workflow_dependency", "nonexistent_workflow_dependency"),
            ("class Step: pass", "WorkflowStep"),
            (PROBE_STEP.replace("def run(self, context, config):", "def run(self):"), "run"),
        ):
            with self.subTest(code=code):
                (self.root / "scripts" / "broken.py").write_text(code, encoding="utf-8")
                result = self.run_script(script="validate_workflow")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("review", result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class WorkflowExecutionTests(WorkflowTestCase):
    def test_prints_run_id_at_start_and_completion_after_the_last_step(self):
        self.write_workflow(WORK_SETTINGS + """\
next_step:
  type: plain
  script_path: scripts/probe.py
  label: next
  message: Next step started
steps: [$work_settings, $next_step]
""")
        result = self.run_script(answers="review\n\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        (run_id,) = self.rows()
        self.assertTrue(
            result.stdout.endswith(
                f"Run started. Run ID {run_id}\nNext step started\nWorkflow complete.\n"
            ),
            result.stdout,
        )

    def test_invalid_later_step_stops_before_database_setup_or_first_step(self):
        self.write_workflow("""\
settings: {}
steps: [$first, $second]
first: {type: plain, script_path: scripts/probe.py, label: first}
second: {type: plain}
""")
        result = self.run_script()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("second", result.stderr)
        self.assertFalse(self.database.exists())
        self.assertFalse((self.root / "steps.jsonl").exists())

    def test_main_runs_in_yaml_order_and_passes_run_context(self):
        self.write_workflow(WORK_SETTINGS + """\
first: {type: plain, script_path: scripts/probe.py, label: first}
second: {type: plain, script_path: scripts/probe.py, label: second}
steps: [$work_settings, $second, $first]
""")
        result = self.run_script("--set", "work-name=review")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.strip()
        settings = {"work-name": "review", "dir": "./.plans/review"}
        records = (self.root / "steps.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(record) for record in records], [
            ["second", run_id, settings],
            ["first", run_id, settings],
        ])
        self.assertEqual(self.rows(), {run_id: settings})

    def test_main_uses_workflow_from_current_directory(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.write_workflow("settings: {}\nsteps: []\n", "elsewhere/workflow.yml")
        result = self.run_script(cwd=elsewhere)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.database.exists())

    def test_main_uses_explicit_path(self):
        self.write_workflow("settings: {}\nsteps: []\n", "custom.yml")
        result = self.run_script("custom.yml")

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_workflow_reports_path_before_setup_or_prompts(self):
        result = self.run_script()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("workflow.yml", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.database.exists())

    def test_harness_launches_example_and_forwards_input_arguments(self):
        shutil.copy2(PROJECT / "harness", self.root / "harness")
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        (self.root / "examples").mkdir()
        shutil.copy2(PROJECT / "examples" / "workflow.yml", self.root / "examples" / "workflow.yml")

        result = subprocess.run(
            ["./harness", "--set", "work-name=launcher"],
            cwd=self.root, input="", capture_output=True, text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.rows()[result.stdout.strip()], {"work-name": "launcher", "dir": "./.plans/launcher"}
        )


class CommandLineInputTests(WorkflowTestCase):
    def test_generic_input_uses_declared_names_for_each_step(self):
        self.write_workflow("""\
settings:
  title: {type: mandatory}
  author: {type: mandatory}
title_input: {type: command_line_input, script_path: scripts/command_line_input.py, input: [title]}
author_input: {type: command_line_input, script_path: scripts/command_line_input.py, input: [author]}
probe: {type: plain, script_path: scripts/probe.py, label: result}
steps: [$title_input, $author_input, $probe]
""")
        result = self.run_script("--set", "title=review", "--set", "author=Daniel")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        record = json.loads((self.root / "steps.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(record, ["result", None, {"title": "review", "author": "Daniel"}])
        self.assertEqual(self.rows(), {})

    def test_supplied_values_skip_prompts_and_omit_absent_optional_input(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script("--set", "work-name=review")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.strip()
        self.assertEqual(self.rows()[run_id], {"work-name": "review", "dir": "./.plans/review"})

    def test_prompts_follow_yaml_order_and_enter_skips_optional_input(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script(answers="review\n\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(result.stdout.index("work-name"), result.stdout.index("issue-key"))
        self.assertEqual(list(self.rows().values()), [{"work-name": "review", "dir": "./.plans/review"}])

    def test_invalid_declarations_or_arguments_fail_before_setup(self):
        for contents, arguments, expected in (
            (WORK_SETTINGS.replace("type: mandatory", "type: unknown"), (), "work-name"),
            (WORK_SETTINGS, ("--set", "work-name=review", "--set", "wrong=1"), "wrong"),
            (WORK_SETTINGS, ("--set", "issue-key=ABC-123"), "work-name"),
            (WORK_SETTINGS, ("--set", "work-name="), "work-name"),
        ):
            with self.subTest(arguments=arguments):
                self.write_workflow(contents + "steps: [$work_settings]\n")
                result = self.run_script(*arguments)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse(self.database.exists())

    def test_blank_mandatory_answer_stops_before_saving_settings(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script(answers="\n")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("work-name", result.stderr)
        self.assertEqual(self.rows(), {})


class WorkSettingsTests(WorkflowTestCase):
    def test_saves_one_row_per_run_with_resolved_and_optional_values(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        first = self.run_script("--set", "work-name=review", "--set", "issue-key=ABC-123")
        second = self.run_script("--set", "work-name=prototype")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        first_id = str(UUID(first.stdout.strip()))
        second_id = str(UUID(second.stdout.strip()))
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(self.rows(), {
            first_id: {"work-name": "review", "issue-key": "ABC-123", "dir": "./.plans/review"},
            second_id: {"work-name": "prototype", "dir": "./.plans/prototype"},
        })

    def test_unresolved_template_stops_before_saving_settings(self):
        self.write_workflow(WORK_SETTINGS.replace("{work-name}", "{issue-key}") + "steps: [$work_settings]\n")
        result = self.run_script("--set", "work-name=review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dir", result.stderr)
        self.assertIn("issue-key", result.stderr)
        self.assertEqual(self.rows(), {})
