import json
import os
import shlex
import signal
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from agent_fixtures import STARTER_OPENCODE_MODEL, install_codex_fixture, install_opencode_fixture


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
OBSERVING_STEP = """\
import time
from pathlib import Path

from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        context.observation.record_input("label", config["label"])
        context.observation.record_output("result", {"label": config["label"]})
        if config.get("wait_for"):
            Path(config["wait_for"]["started"]).write_text("started", encoding="utf-8")
            while not Path(config["wait_for"]["continue"]).exists():
                time.sleep(0.01)
        if config.get("failure"):
            raise RuntimeError(config["failure"])
        if config.get("interrupt"):
            raise KeyboardInterrupt
        return context
"""
TRIGGER_STEP = """\
import sqlite3

from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        with sqlite3.connect(".harness/db.sqlite3") as database:
            database.execute(config["sql"])
        return context
"""


class WorkflowTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        shutil.copytree(PROJECT / "scripts", self.root / "scripts")
        shutil.copy2(PROJECT / "pyproject.toml", self.root / "pyproject.toml")
        (self.root / "scripts" / "probe.py").write_text(PROBE_STEP, encoding="utf-8")
        (self.root / "scripts" / "observing.py").write_text(OBSERVING_STEP, encoding="utf-8")
        (self.root / "scripts" / "trigger.py").write_text(TRIGGER_STEP, encoding="utf-8")
        self.database = self.root / ".harness" / "db.sqlite3"

    def write_workflow(self, contents, path="workflow.yml"):
        (self.root / path).write_text(contents, encoding="utf-8")

    def run_script(self, *arguments, script="main", answers="", cwd=None, environment=None):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts" / f"{script}.py"), *arguments],
            cwd=cwd or self.root,
            env={**os.environ, **environment} if environment is not None else None,
            input=answers,
            capture_output=True,
            text=True,
        )

    def rows(self):
        with closing(sqlite3.connect(self.database)) as database:
            rows = database.execute("SELECT run_id, settings FROM run_settings").fetchall()
        return {run_id: json.loads(settings) for run_id, settings in rows}

    def database_rows(self, query, parameters=()):
        with closing(sqlite3.connect(self.database)) as database:
            return database.execute(query, parameters).fetchall()

    def run_workflow(self, contents, *arguments, answers=""):
        self.write_workflow(contents)
        return self.run_script(*arguments, answers=answers)

    def wait_for_file(self, path, process):
        deadline = time.monotonic() + 5
        while not path.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if not path.exists():
            if process.poll() is None:
                process.terminate()
            _, stderr = process.communicate(timeout=5)
            self.fail(f"step did not create {path}: {stderr}")


class WorkflowValidationTests(WorkflowTestCase):
    def test_standalone_validation_loads_valid_referenced_steps(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script("--set", "work-name=review", script="validate_workflow")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.database.exists())

    def test_relative_custom_script_and_file_resolve_from_the_workflow_directory(self):
        directory = self.root / "configuration"
        scripts = directory / "steps"
        scripts.mkdir(parents=True)
        (directory / "context.txt").write_text("project context", encoding="utf-8")
        (scripts / "read.py").write_text("""\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        if not (context.workflow_path.parent / config['input_file']).is_file():
            raise ValueError('missing input file')

    def run(self, context, config):
        print((context.workflow_path.parent / config['input_file']).read_text(encoding='utf-8'))
        return context
""", encoding="utf-8")
        self.write_workflow("""\
settings: {}
read: {type: plain, script_path: steps/read.py, input_file: context.txt}
steps: [$read]
""", "configuration/workflow.yml")

        result = self.run_script("configuration/workflow.yml")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "project context")
        self.assertTrue(self.database.is_file())

    def test_validation_rejects_multiple_steps_that_create_the_run(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings, $work_settings]\n")
        result = self.run_script("--set", "work-name=review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run settings are already configured", result.stderr)
        self.assertFalse(self.database.exists())

    def test_invalid_configuration_leaves_an_existing_database_unchanged(self):
        self.write_workflow("settings: {}\nsteps: []\n")
        successful = self.run_script()
        self.assertEqual(successful.returncode, 0, successful.stderr)
        before = self.database.read_bytes()

        self.write_workflow("settings: {}\nsteps: [$missing]\n")
        result = self.run_script()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)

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
        self.assertIn("Next step started", result.stdout)
        self.assertIn(f"Run started. Run ID {run_id}", result.stderr)
        self.assertIn("[1/2] work_settings started", result.stderr)
        self.assertIn("[2/2] next_step started", result.stderr)
        self.assertIn("[2/2] next_step succeeded in ", result.stderr)
        self.assertIn("Workflow complete.", result.stderr)
        self.assertLess(result.stderr.index(f"Run started. Run ID {run_id}"), result.stderr.index("[1/2]"))
        self.assertLess(result.stderr.index("[2/2] next_step succeeded"), result.stderr.index("Workflow complete."))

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

    def test_steps_are_counted_in_validated_order_including_repeated_entries(self):
        self.write_workflow("""\
settings: {}
review:
  type: plain
  script_path: scripts/probe.py
  label: review
steps: [$review, $review]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[1/2] review started", result.stderr)
        self.assertIn("[2/2] review started", result.stderr)
        self.assertEqual(
            [json.loads(line)[0] for line in (self.root / "steps.jsonl").read_text().splitlines()],
            ["review", "review"],
        )
        outcomes = self.database_rows(
            "SELECT status, duration_ns FROM worklog "
            "WHERE origin_id IS NULL AND status = 'succeeded' ORDER BY step_index"
        )
        self.assertEqual([status for status, _ in outcomes], ["succeeded", "succeeded"])
        self.assertTrue(all(duration >= 0 for _, duration in outcomes))

    def test_empty_workflow_records_a_completed_zero_step_run(self):
        result = self.run_workflow("settings: {}\nsteps: []\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        self.assertIn(f"Run started. Run ID {run_id}", result.stderr)
        self.assertIn("Workflow complete.", result.stderr)
        self.assertEqual(
            self.database_rows(
                "SELECT step_count, status, finished_at IS NOT NULL FROM workflow_run WHERE run_id = ?",
                (run_id,),
            ),
            [(0, "succeeded", 1)],
        )

    def test_running_run_and_first_step_are_saved_while_step_waits_for_input(self):
        started = self.root / "started"
        proceed = self.root / "proceed"
        self.write_workflow(f"""\
settings: {{}}
wait:
  type: plain
  script_path: scripts/observing.py
  label: wait
  wait_for: {{started: {started}, continue: {proceed}}}
steps: [$wait]
""")
        process = subprocess.Popen(
            [sys.executable, str(self.root / "scripts" / "main.py")], cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.wait_for_file(started, process)
        self.assertEqual(self.database_rows("SELECT status FROM workflow_run"), [("running",)])
        self.assertEqual(
            self.database_rows("SELECT status, step_index FROM worklog WHERE origin_id IS NULL"),
            [("running", 1)],
        )

        proceed.touch()
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout, "")

    def test_failure_records_duration_category_and_stops_before_next_step(self):
        self.write_workflow("""\
settings: {}
broken: {type: plain, script_path: scripts/observing.py, label: broken, failure: private-detail}
after: {type: plain, script_path: scripts/probe.py, label: after}
steps: [$broken, $after]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertIn("[1/2] broken failed in ", result.stderr)
        self.assertIn("step_failed", result.stderr)
        self.assertIn("Workflow failed.", result.stderr)
        self.assertFalse((self.root / "steps.jsonl").exists())
        self.assertEqual(
            self.database_rows(
                "SELECT status, duration_ns, error_category FROM worklog "
                "WHERE origin_id IS NULL AND status = 'failed'"
            )[0][0],
            "failed",
        )
        duration, category = self.database_rows(
            "SELECT duration_ns, error_category FROM worklog "
            "WHERE origin_id IS NULL AND status = 'failed'"
        )[0]
        self.assertGreaterEqual(duration, 0)
        self.assertEqual(category, "step_failed")

    def test_interrupt_records_duration_and_exits_130(self):
        started = self.root / "started"
        proceed = self.root / "proceed"
        self.write_workflow(f"""\
settings: {{}}
stop:
  type: plain
  script_path: scripts/observing.py
  label: stop
  wait_for: {{started: {started}, continue: {proceed}}}
steps: [$stop]
""")
        with subprocess.Popen(
            [sys.executable, "scripts/main.py"],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                self.wait_for_file(started, process)
                process.send_signal(signal.SIGINT)
                _, stderr = process.communicate(timeout=5)
            finally:
                if process.poll() is None:
                    process.kill()

        self.assertEqual(process.returncode, 130, stderr)
        self.assertIn("[1/1] stop interrupted in ", stderr)
        self.assertIn("Workflow interrupted.", stderr)
        duration, status = self.database_rows(
            "SELECT duration_ns, status FROM worklog WHERE origin_id IS NULL AND status = 'interrupted'"
        )[0]
        self.assertGreater(duration, 0)
        self.assertEqual(status, "interrupted")

    def test_main_uses_workflow_from_current_directory(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.write_workflow("settings: {}\nsteps: []\n", "elsewhere/workflow.yml")
        result = self.run_script(cwd=elsewhere)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((elsewhere / ".harness" / "db.sqlite3").exists())
        self.assertFalse(self.database.exists())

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

    def test_harness_runs_invoking_project_workflow_and_forwards_input_arguments(self):
        shutil.copy2(PROJECT / "harness", self.root / "harness")
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        shutil.copytree(PROJECT / "examples", self.root / "examples")
        starter = (PROJECT / "examples" / "workflow.yml").read_text(encoding="utf-8")
        self.write_workflow(starter.replace("  skills:\n    - grilling\n", ""))
        bin_dir = self.root / "bin"
        install_codex_fixture(bin_dir, "pass\n")
        install_opencode_fixture(bin_dir, model=STARTER_OPENCODE_MODEL)

        result = subprocess.run(
            ["./harness", "--set", "work-name=launcher"],
            cwd=self.root, input="", capture_output=True, text=True,
            env={
                **os.environ,
                "PATH": os.pathsep.join((str(bin_dir), os.defpath)),
                "OPENCODE_FIXTURE_LOG": str(self.root / "opencode.jsonl"),
            },
        )

        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(
            self.rows()[result.stdout.strip()], {"work-name": "launcher", "dir": "./.plans/launcher"}
        )
        self.assertTrue(UUID(result.stdout.strip()))
        self.assertIn("[1/4] workflow_validation succeeded", result.stderr)
        self.assertIn("[2/4] work_settings started", result.stderr)
        self.assertIn("[3/4] articulate_problem interrupted", result.stderr)
        self.assertIn("terminal_required", result.stderr)
        self.assertEqual(
            self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(2,)]
        )

    def test_start_write_failure_prevents_the_step_from_running(self):
        initial = self.run_workflow("settings: {}\nsteps: []\n")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        with closing(sqlite3.connect(self.database)) as database:
            database.execute(
                """CREATE TRIGGER reject_runner_start BEFORE INSERT ON worklog
                WHEN NEW.origin_id IS NULL AND NEW.status = 'running'
                BEGIN SELECT RAISE(FAIL, 'runner start blocked'); END"""
            )
        self.write_workflow("""\
settings: {}
next: {type: plain, script_path: scripts/probe.py, label: next}
steps: [$next]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not save workflow progress (step start).", result.stderr)
        self.assertFalse((self.root / "steps.jsonl").exists())

    def test_outcome_write_failure_stops_before_the_next_step(self):
        self.write_workflow("""\
settings: {}
install:
  type: plain
  script_path: scripts/trigger.py
  sql: >-
    CREATE TRIGGER reject_second_outcome BEFORE INSERT ON worklog
    WHEN NEW.origin_id IS NULL AND NEW.step_index = 2 AND NEW.status = 'succeeded'
    BEGIN SELECT RAISE(FAIL, 'outcome blocked'); END
next: {type: plain, script_path: scripts/probe.py, label: next}
after: {type: plain, script_path: scripts/probe.py, label: after}
steps: [$install, $next, $after]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not save workflow progress (step outcome).", result.stderr)
        self.assertEqual(
            [json.loads(line)[0] for line in (self.root / "steps.jsonl").read_text().splitlines()],
            ["next"],
        )

    def test_terminal_run_write_failure_exits_one_after_final_step(self):
        self.write_workflow("""\
settings: {}
install:
  type: plain
  script_path: scripts/trigger.py
  sql: >-
    CREATE TRIGGER reject_run_finish BEFORE UPDATE OF status ON workflow_run
    WHEN NEW.status = 'succeeded'
    BEGIN SELECT RAISE(FAIL, 'run finish blocked'); END
steps: [$install]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not save workflow progress (run outcome).", result.stderr)

    def test_interruption_outcome_write_failure_exits_one(self):
        self.write_workflow("""\
settings: {}
install:
  type: plain
  script_path: scripts/trigger.py
  sql: >-
    CREATE TRIGGER reject_interruption BEFORE INSERT ON worklog
    WHEN NEW.origin_id IS NULL AND NEW.step_index = 2 AND NEW.status = 'interrupted'
    BEGIN SELECT RAISE(FAIL, 'interrupt blocked'); END
stop: {type: plain, script_path: scripts/observing.py, label: stop, interrupt: true}
steps: [$install, $stop]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not save workflow progress (step outcome).", result.stderr)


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
        run_id = str(UUID(result.stdout.strip()))
        record = json.loads((self.root / "steps.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(record, ["result", run_id, {"title": "review", "author": "Daniel"}])
        self.assertEqual(self.rows(), {})
        self.assertIn("[1/3] title_input started", result.stderr)
        self.assertIn("[3/3] probe succeeded in ", result.stderr)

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

    def test_blank_mandatory_answers_retry_the_same_field(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script(answers="\n \t\nreview\n\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("work-name (mandatory):"), 3)
        self.assertEqual(result.stderr.count("work-name is required."), 2)
        self.assertGreater(result.stdout.index("issue-key (optional):"), result.stdout.rindex("work-name"))
        self.assertEqual(list(self.rows().values()), [{"work-name": "review", "dir": "./.plans/review"}])
        self.assertEqual(
            self.database_rows("SELECT status FROM worklog ORDER BY id"),
            [("running",), ("succeeded",)],
        )

    def test_input_ending_during_a_mandatory_retry_stops_before_saving_settings(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")
        result = self.run_script(answers="\n")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("work-name", result.stderr)
        self.assertEqual(self.rows(), {})
        self.assertEqual(self.database_rows("SELECT status FROM workflow_run"), [("failed",)])
        self.assertEqual(
            self.database_rows(
                "SELECT status, error_category FROM worklog WHERE origin_id IS NULL AND status = 'failed'"
            ),
            [("failed", "input_ended")],
        )


class WorkSettingsTests(WorkflowTestCase):
    def test_run_settings_are_saved_with_the_successful_step_outcome(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")

        result = self.run_script("--set", "work-name=review")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.strip()
        self.assertEqual(self.rows()[run_id], {"work-name": "review", "dir": "./.plans/review"})
        self.assertEqual(
            self.database_rows(
                "SELECT status FROM worklog WHERE run_id = ? AND origin_id IS NULL", (run_id,)
            ),
            [("running",), ("succeeded",)],
        )
        self.assertEqual(
            self.database_rows(
                "SELECT completed_steps FROM workflow_run_state WHERE run_id = ?", (run_id,)
            ),
            [(1,)],
        )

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
        self.assertEqual(
            self.database_rows("SELECT run_id FROM workflow_run ORDER BY run_id"),
            sorted([(first_id,), (second_id,)]),
        )

    def test_unresolved_template_stops_before_saving_settings(self):
        self.write_workflow(WORK_SETTINGS.replace("{work-name}", "{issue-key}") + "steps: [$work_settings]\n")
        result = self.run_script("--set", "work-name=review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dir", result.stderr)
        self.assertIn("issue-key", result.stderr)
        self.assertEqual(self.rows(), {})
