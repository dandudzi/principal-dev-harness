import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from test_workflow import WORK_SETTINGS, WorkflowTestCase


WORKFLOW = """\
settings: {}
probe: {type: plain, script_path: scripts/observed.py}
steps: [$probe]
"""
OBSERVED_STEP = """\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        return context
"""


class StepHistoryTests(WorkflowTestCase):
    def setUp(self):
        super().setUp()
        self.script = self.root / "scripts" / "observed.py"
        self.script.write_text(OBSERVED_STEP, encoding="utf-8")
        self.write_workflow(WORKFLOW)

    def query(self, statement):
        with closing(sqlite3.connect(self.database)) as database:
            return database.execute(statement).fetchall()

    def test_saves_the_hash_of_the_yaml_used_for_validation(self):
        self.script.write_text(
            "from pathlib import Path\n" + OBSERVED_STEP.replace(
                "        pass",
                "        with Path('workflow.yml').open('a') as workflow:\n"
                "            workflow.write('# Changed after parsing\\n')",
            ),
            encoding="utf-8",
        )
        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        expected = hashlib.sha256(WORKFLOW.encode()).hexdigest()
        self.assertEqual(self.query("SELECT config_hash FROM workflow_run"), [(expected,)])
        self.assertNotEqual((self.root / "workflow.yml").read_text(), WORKFLOW)

    def test_reuses_a_step_version_until_the_yaml_hash_changes(self):
        for contents in (WORKFLOW, WORKFLOW, WORKFLOW + "# Same settings, different bytes\n"):
            self.write_workflow(contents)
            result = self.run_script()
            self.assertEqual(result.returncode, 0, result.stderr)

        history = self.query(
            "SELECT step_version, config_hash FROM worklog WHERE status = 'running' ORDER BY id"
        )
        self.assertEqual([version for version, _ in history], ["1", "1", "2"])
        self.assertEqual(history[0][1], history[1][1])
        self.assertNotEqual(history[1][1], history[2][1])

    def test_concurrent_runs_keep_a_shared_step_version_for_the_same_hash(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.run_script)
            second = executor.submit(self.run_script)
            for result in (first.result(), second.result()):
                self.assertEqual(result.returncode, 0, result.stderr)

        self.assertEqual(
            self.query("SELECT step_version FROM worklog WHERE status = 'running'"),
            [("1",), ("1",)],
        )

    def test_multiple_steps_report_safe_details_through_the_shared_contract(self):
        self.script.write_text(
            OBSERVED_STEP.replace(
                "        return context",
                "        context.observation.record_input('format', config['format'])\n"
                "        context.observation.record_output('count', config['count'])\n"
                "        return context",
            ),
            encoding="utf-8",
        )
        self.write_workflow("""\
settings: {}
first: {type: plain, script_path: scripts/observed.py, format: text, count: 2}
second: {type: plain, script_path: scripts/observed.py, format: json, count: 3}
steps: [$first, $second]
""")
        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.query("SELECT inputs, outputs FROM worklog WHERE status = 'succeeded' ORDER BY id")
        self.assertEqual(
            [(json.loads(inputs), json.loads(outputs)) for inputs, outputs in rows],
            [({"format": "text"}, {"count": 2}), ({"format": "json"}, {"count": 3})],
        )

    def test_private_input_and_exception_text_stay_out_of_observability(self):
        private_value = "PRIVATE-INPUT-4586"
        exception_text = "PRIVATE-EXCEPTION-9524"
        self.write_workflow(WORK_SETTINGS + """\
probe: {type: plain, script_path: scripts/observed.py}
steps: [$work_settings, $probe]
""")
        for error in (
            f"ValueError({exception_text!r})",
            f"StepError({exception_text!r}, {private_value!r})",
        ):
            with self.subTest(error=error):
                self.script.write_text(
                    "from workflow_step import StepError\n"
                    + OBSERVED_STEP.replace("return context", f"raise {error}"),
                    encoding="utf-8",
                )
                result = self.run_script("--set", f"work-name={private_value}")

                self.assertNotEqual(result.returncode, 0)
                records = self.query("SELECT inputs, outputs, error_category FROM worklog")
                for secret in (private_value, exception_text):
                    self.assertNotIn(secret, result.stderr)
                    self.assertNotIn(secret, repr(records))

    def test_incomplete_observation_reference_fails_without_saving_its_content(self):
        self.script.write_text(
            OBSERVED_STEP.replace(
                "        return context",
                "        context.observation.record_output('record', {'record_type': 'private'})\n"
                "        return context",
            ),
            encoding="utf-8",
        )
        result = self.run_script()

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            self.query("SELECT status, error_category, outputs FROM worklog ORDER BY id"),
            [("running", None, None), ("failed", "invalid_observation", "{}")],
        )

    def test_recording_progress_preserves_workflow_messages(self):
        setup = self.run_script(script="setup")
        self.assertEqual(setup.returncode, 0, setup.stderr)
        with closing(sqlite3.connect(self.database)) as database:
            database.execute(
                "INSERT INTO event VALUES (3, 'Command', 'message', '{}', '2026-01-01T00:00:00Z')"
            )
            database.commit()
        original = self.query("SELECT * FROM event")

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.query("SELECT id FROM worklog"))
        self.assertEqual(self.query("SELECT * FROM event"), original)
