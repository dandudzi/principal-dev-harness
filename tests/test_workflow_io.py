import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from workflow_io import (
    WorkflowItem,
    check_items_available,
    compile_items,
    producer_for,
    validate_declared_inputs,
)
from workflow_step import RunContext
from interactive import codex_command


class _Step:
    def __init__(self, inputs=(), outputs=()):
        self.inputs = inputs
        self.outputs = outputs


class WorkflowIoTests(unittest.TestCase):
    def test_compiles_normalized_file_items(self):
        self.assertEqual(
            compile_items([{"file": {"name": "notes/./problem.md"}}], "input"),
            (WorkflowItem("file", "notes/problem.md"),),
        )

    def test_rejects_unsafe_file_items(self):
        for name in ("", "/tmp/problem.md", "../problem.md", "notes/../../problem.md", "."):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    compile_items([{"file": {"name": name}}], "output")

    def test_nearest_earlier_producer_wins(self):
        item = WorkflowItem("file", "problem.md")
        steps = [_Step(outputs=(item,)), _Step(outputs=(item,)), _Step(inputs=(item,))]

        self.assertEqual(producer_for(steps, 3, item), 2)
        validate_declared_inputs(steps)

    def test_missing_earlier_producer_is_rejected(self):
        item = WorkflowItem("file", "problem.md")
        with self.assertRaisesRegex(ValueError, "no earlier producer"):
            validate_declared_inputs([_Step(inputs=(item,))])

    def test_availability_requires_a_nonempty_regular_file_in_the_run_directory(self):
        item = WorkflowItem("file", "problem.md")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.yml"
            workflow.write_text("settings: {}\nsteps: []\n", encoding="utf-8")
            context = RunContext({}, {}, settings={"dir": ".plans/work"}, workflow_path=workflow)
            target = root / ".plans/work/problem.md"
            target.parent.mkdir(parents=True)

            self.assertEqual(check_items_available(context, (item,)), ())
            target.touch()
            self.assertEqual(check_items_available(context, (item,)), ())
            target.write_text("ready", encoding="utf-8")
            self.assertEqual(check_items_available(context, (item,)), (item,))

    def test_availability_rejects_an_unsafe_item_even_if_its_path_exists(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.yml"
            workflow.write_text("settings: {}\nsteps: []\n", encoding="utf-8")
            context = RunContext({}, {}, settings={"dir": ".plans/work"}, workflow_path=workflow)

            with self.assertRaises(ValueError):
                check_items_available(context, (WorkflowItem("file", "../outside.md"),))

    def test_availability_allows_an_in_directory_symlink_to_a_regular_file(self):
        item = WorkflowItem("file", "linked.md")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.yml"
            workflow.write_text("settings: {}\nsteps: []\n", encoding="utf-8")
            context = RunContext({}, {}, settings={"dir": ".plans/work"}, workflow_path=workflow)
            run_directory = root / ".plans/work"
            run_directory.mkdir(parents=True)
            (run_directory / "source.md").write_text("ready", encoding="utf-8")
            (run_directory / "linked.md").symlink_to("source.md")

            self.assertEqual(check_items_available(context, (item,)), (item,))

    def test_interactive_prompt_marks_skills_and_describes_available_or_accepted_missing_inputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.yml"
            workflow.write_text("settings: {}\nsteps: []\n", encoding="utf-8")
            context = RunContext({}, {}, settings={"dir": ".plans/work"}, workflow_path=workflow)
            run_directory = root / ".plans/work"
            run_directory.mkdir(parents=True)
            source = run_directory / "articulated_problem.md"
            source.write_text("ready", encoding="utf-8")
            config = {
                "type": "interactive",
                "harness": "codex",
                "initial_prompt": "Define the problem.",
                "skills": ["grilling"],
                "input": [{"file": {"name": "articulated_problem.md"}}],
                "output": [{"file": {"name": "problem_definition.md"}}],
            }

            command = codex_command(context, config)

            prompt = command[-1]
            self.assertIn("$grilling", prompt)
            self.assertIn(f"Input file: {json.dumps(str(source.resolve()))}", prompt)
            source.unlink()
            accepted = codex_command(
                context, config, accepted_missing={("file", "articulated_problem.md")},
            )[-1]
            self.assertIn("Accepted missing input: file: articulated_problem.md.", accepted)
            source.write_text("restored", encoding="utf-8")
            restored = codex_command(
                context, config, accepted_missing={("file", "articulated_problem.md")},
            )[-1]
            self.assertIn(f"Input file: {json.dumps(str(source.resolve()))}", restored)
            self.assertNotIn("Accepted missing input", restored)

