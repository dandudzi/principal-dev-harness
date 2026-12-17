"""End-to-end acceptance coverage for the starter problem-definition workflow."""

import json
import os
import shutil
import subprocess
import sys

from agent_fixtures import STARTER_OPENCODE_MODEL, install_opencode_fixture
from test_interactive_workflow import InteractiveWorkflowTestCase
from test_workflow import PROJECT


PROBLEM_WORKFLOW = """\
settings:
  work-name: {type: mandatory}
  dir: ./.plans/{work-name}
  agents:
    - agent: {name: default, harness: codex}
workflow_validation: {type: workflow_validation}
work_settings: {type: command_line_input, input: [work-name]}
articulate_problem:
  type: interactive
  agent: default
  initial_prompt: Write the articulated problem.
  output:
    - file: {name: articulated_problem.md}
problem_definition:
  type: interactive
  agent: default
  initial_prompt: Define the scope.
  skills: [grilling]
  input:
    - file: {name: articulated_problem.md}
  output:
    - file: {name: problem_definition.md}
steps: [$workflow_validation, $work_settings, $articulate_problem, $problem_definition]
"""

MULTI_OUTPUT_WORKFLOW = """\
settings:
  work-name: {type: mandatory}
  dir: ./.plans/{work-name}
  agents:
    - agent: {name: default, harness: codex}
workflow_validation: {type: workflow_validation}
work_settings: {type: command_line_input, input: [work-name]}
articulate_problem:
  type: interactive
  agent: default
  initial_prompt: Write both artifacts.
  output:
    - file: {name: first.md}
    - file: {name: second.md}
steps: [$workflow_validation, $work_settings, $articulate_problem]
"""


class ProblemDefinitionWorkflowTests(InteractiveWorkflowTestCase):
    """Run the public Harness command with agent test doubles."""

    def setUp(self):
        super().setUp()
        shutil.copytree(PROJECT / "examples", self.root / "examples")

    def install_codex_with_skills(self):
        return self.install_codex("""\
import json
import os
import re
import sys
import time
from pathlib import Path


def record(value):
    path = os.environ.get('CODEX_LOG')
    if path:
        with Path(path).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(value) + '\\n')


if 'app-server' in sys.argv[1:]:
    for line in sys.stdin:
        request = json.loads(line)
        record({'kind': 'app-server', 'request': request})
        if request['method'] == 'initialize':
            print(json.dumps({
                'jsonrpc': '2.0', 'id': request['id'], 'result': {},
            }), flush=True)
            continue
        if request['method'] == 'config/read':
            print(json.dumps({'id': request['id'], 'result': {'config': {}}}), flush=True)
            continue
        if request['method'] == 'model/list':
            print(json.dumps({'id': request['id'], 'result': {'data': [{
                'id': 'gpt-6.2-sol', 'model': 'gpt-6.2-sol', 'isDefault': True,
                'supportedReasoningEfforts': [{'reasoningEffort': 'high'}],
            }]}}), flush=True)
            continue
        if request['method'] != 'skills/list':
            continue
        if os.environ.get('CODEX_SKILLS') == 'malformed':
            print('not JSON', flush=True)
            continue
        if os.environ.get('CODEX_SKILLS') == 'unavailable':
            skills = []
        else:
            skills = [{'name': 'grilling', 'enabled': not Path('skill-disabled').exists()}]
        print(json.dumps({
            'jsonrpc': '2.0', 'id': request['id'],
            'result': {'data': [{'cwd': os.getcwd(), 'skills': skills, 'errors': []}]},
        }), flush=True)
    raise SystemExit

prompt = sys.argv[-1]
record({'kind': 'launch', 'argv': sys.argv[1:], 'prompt': prompt})
paths = [json.loads(value) for value in re.findall(r'^Write output file: (.+)$', prompt, re.M)]
mode = os.environ.get('CODEX_MODE', 'write')
definition_launches = sum(
    1 for line in Path(os.environ['CODEX_LOG']).read_text(encoding='utf-8').splitlines()
    if json.loads(line).get('kind') == 'launch' and 'problem_definition.md' in json.loads(line)['prompt']
)
launches = sum(
    1 for line in Path(os.environ['CODEX_LOG']).read_text(encoding='utf-8').splitlines()
    if json.loads(line).get('kind') == 'launch'
)
if mode == 'missing_articulated' and any(path.endswith('articulated_problem.md') for path in paths):
    raise SystemExit
if mode == 'missing_definition' and any(path.endswith('problem_definition.md') for path in paths):
    raise SystemExit
if mode == 'first_definition_missing' and any(path.endswith('problem_definition.md') for path in paths) and definition_launches == 1:
    raise SystemExit
if mode == 'first_multi_missing' and launches == 1:
    raise SystemExit
for path in paths:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('Produced by fake Codex', encoding='utf-8')
if mode == 'disable_skill_after_articulation' and any(path.endswith('articulated_problem.md') for path in paths):
    Path('skill-disabled').touch()
if mode == 'remove_articulated_before_consumer' and any(path.endswith('articulated_problem.md') for path in paths):
    ready = Path(os.environ['CODEX_READY'])
    release = Path(os.environ['CODEX_RELEASE'])
    ready.touch()
    while not release.exists():
        time.sleep(0.01)
""", custom_metadata=True)

    def codex_environment(self, **extra):
        log = self.root / "codex.jsonl"
        return {
            "PATH": os.pathsep.join((str(self.root / "bin"), os.environ["PATH"])),
            "CODEX_LOG": str(log),
            **extra,
        }

    def launch_records(self):
        log = self.root / "codex.jsonl"
        if not log.exists():
            return []
        return [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
            if json.loads(line)["kind"] == "launch"
        ]

    def run_cli(self, *arguments, environment=None):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts" / "cli.py"), *arguments],
            cwd=self.root,
            env={**os.environ, **(environment or {})},
            capture_output=True,
            text=True,
            timeout=10,
        )

    def start_cli_in_terminal(self, *arguments, environment=None):
        return self.start_in_terminal(
            *arguments, script="cli", environment=environment,
        )

    def test_starter_runs_validation_then_fresh_opencode_and_codex_sessions(self):
        self.install_codex_with_skills()
        install_opencode_fixture(self.root / "bin", model=STARTER_OPENCODE_MODEL)
        opencode_log = self.root / "opencode.jsonl"
        initialized = self.run_cli("init")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        workflow = (self.root / "workflow.yml").read_text(encoding="utf-8")
        self.assertIn("steps:\n  - $workflow_validation\n  - $work_settings", workflow)
        self.assertIn("  - $problem_definition", workflow)

        environment = self.codex_environment(OPENCODE_FIXTURE_LOG=str(opencode_log))
        pid, terminal = self.start_cli_in_terminal(
            "--set", "work-name=review", environment=environment,
        )
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 0, output)
        self.assertLess(output.index("terminal OpenCode session"), output.index("terminal Codex session"))
        opencode_records = [json.loads(line) for line in opencode_log.read_text(encoding="utf-8").splitlines()]
        [opencode_launch] = [entry["argv"] for entry in opencode_records if entry.get("argv", [])[:1] == ["--session"]]
        self.assertIn("articulated_problem.md", opencode_launch[-1])
        launches = self.launch_records()
        self.assertEqual(len(launches), 1)
        self.assertIn("$grilling", launches[0]["prompt"])
        self.assertIn("articulated_problem.md", launches[0]["prompt"])
        self.assertTrue((self.root / ".plans/review/problem_definition.md").is_file())
        self.assertEqual(
            self.database_rows(
                "SELECT step_index, status FROM worklog WHERE status != 'running' ORDER BY id"
            ),
            [(1, "succeeded"), (2, "succeeded"), (3, "succeeded"), (4, "succeeded")],
        )

    def test_missing_required_skill_stops_before_database_setup_or_agent_launch(self):
        self.install_codex_with_skills()
        self.write_workflow(PROBLEM_WORKFLOW)

        result = self.run_cli(
            "--set", "work-name=review", environment=self.codex_environment(CODEX_SKILLS="unavailable"),
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("grilling", result.stderr)
        self.assertFalse(self.database.exists())
        self.assertEqual(self.launch_records(), [])

    def test_malformed_skill_reply_stops_before_database_setup(self):
        self.install_codex_with_skills()
        self.write_workflow(PROBLEM_WORKFLOW)

        result = self.run_cli(
            "--set", "work-name=review", environment=self.codex_environment(CODEX_SKILLS="malformed"),
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.database.exists())
        self.assertEqual(self.launch_records(), [])

    def test_automatic_continuation_checks_whether_the_skill_is_still_enabled(self):
        self.install_codex_with_skills()
        self.write_workflow(PROBLEM_WORKFLOW)
        pid, terminal = self.start_cli_in_terminal(
            "--set", "work-name=review",
            environment=self.codex_environment(CODEX_MODE="disable_skill_after_articulation"),
        )
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 1, output)
        self.assertIn("step problem_definition: Codex skill 'grilling' is unavailable or disabled", output)
        self.assertEqual(len(self.launch_records()), 1)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(3,)])
        self.assertFalse((self.root / ".plans/review/problem_definition.md").exists())

    def test_skip_after_a_pause_is_durable_and_tells_the_consumer_about_the_missing_input(self):
        self.install_codex_with_skills()
        self.write_workflow(PROBLEM_WORKFLOW)
        environment = self.codex_environment(CODEX_MODE="missing_articulated")
        pid, terminal = self.start_cli_in_terminal("--set", "work-name=review", environment=environment)
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"p\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)
        self.assertEqual(return_code, 130, output)
        [(run_id,)] = self.database_rows("SELECT run_id FROM workflow_run")
        self.assertEqual(len(self.launch_records()), 1)

        pid, terminal = self.start_cli_in_terminal("resume", run_id, environment=environment)
        prompt = self.wait_for_terminal_text(
            terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:",
        )
        self.assertIn("articulated_problem.md", prompt)
        self.assertEqual(len(self.launch_records()), 1)
        os.write(terminal, b"s\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 0, output)
        launches = self.launch_records()
        self.assertEqual(len(launches), 2)
        self.assertIn("unavailable", launches[1]["prompt"].lower())
        self.assertTrue((self.root / ".plans/review/problem_definition.md").is_file())

    def test_retry_rewinds_to_the_last_producer_and_replays_the_remaining_steps(self):
        self.install_codex_with_skills()
        self.write_workflow(PROBLEM_WORKFLOW)
        ready = self.root / "articulation-ready"
        release = self.root / "release-articulation"
        environment = self.codex_environment(
            CODEX_MODE="remove_articulated_before_consumer",
            CODEX_READY=str(ready),
            CODEX_RELEASE=str(release),
        )
        pid, terminal = self.start_cli_in_terminal("--set", "work-name=review", environment=environment)
        self.wait_for_path(ready, pid)
        (self.root / ".plans/review/articulated_problem.md").unlink()
        release.touch()
        prompt = self.wait_for_terminal_text(
            terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:",
        )
        self.assertIn("Retry from step 3 (articulate_problem)", prompt)
        os.write(terminal, b"r\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 0, output)
        launches = self.launch_records()
        self.assertEqual(len(launches), 3)
        self.assertIn("articulated_problem.md", launches[0]["prompt"])
        self.assertIn("articulated_problem.md", launches[1]["prompt"])
        self.assertIn("problem_definition.md", launches[2]["prompt"])

    def test_can_accept_one_missing_output_and_retry_the_remaining_output(self):
        self.install_codex_with_skills()
        self.write_workflow(MULTI_OUTPUT_WORKFLOW)
        environment = self.codex_environment(CODEX_MODE="first_multi_missing")
        pid, terminal = self.start_cli_in_terminal("--set", "work-name=review", environment=environment)
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"s\n")
        self.wait_for_terminal_text(terminal, "Items to skip (numbers or all):")
        os.write(terminal, b"1\n")
        remaining = self.wait_for_terminal_text(
            terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:",
        )
        self.assertIn("second.md", remaining)
        os.write(terminal, b"r\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 0, output)
        self.assertEqual(len(self.launch_records()), 2)
        self.assertTrue((self.root / ".plans/review/first.md").is_file())
        self.assertTrue((self.root / ".plans/review/second.md").is_file())

    def test_three_retry_limit_survives_a_pause_and_resume_for_the_same_step_error(self):
        self.install_codex_with_skills()
        self.write_workflow(MULTI_OUTPUT_WORKFLOW.replace(
            "first.md", "articulated_problem.md"
        ).replace("second.md", "problem_definition.md"))
        environment = self.codex_environment(CODEX_MODE="missing_articulated")
        pid, terminal = self.start_cli_in_terminal("--set", "work-name=review", environment=environment)
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"r\n")
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"p\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)
        self.assertEqual(return_code, 130, output)
        [(run_id,)] = self.database_rows("SELECT run_id FROM workflow_run")

        pid, terminal = self.start_cli_in_terminal("resume", run_id, environment=environment)
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"r\n")
        self.wait_for_terminal_text(terminal, "Choose [r]etry, [s] resume without selected items, or [p]ause:")
        os.write(terminal, b"r\n")
        capped = self.wait_for_terminal_text(terminal, "Choose [s] resume without selected items, or [p]ause:")
        self.assertIn("Retry limit reached (3)", capped)
        self.assertNotIn("[r]etry", capped)
        os.write(terminal, b"p\n")
        return_code, output = self.wait_for_terminal_process(pid, terminal)

        self.assertEqual(return_code, 130, output)

