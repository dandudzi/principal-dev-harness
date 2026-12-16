import json
import os
import shutil
import subprocess
import sys
import unittest

from test_interactive_workflow import InteractiveWorkflowTestCase, shared_interactive_workflow
from test_workflow import PROJECT


OPENCODE_WORKFLOW = """\
settings:
  dir: ./.plans/run
  agents:
    - agent:
        name: writer
        harness: opencode
{options}write:
  type: interactive
  agent: writer
  initial_prompt: Write the draft.
{skills}  output:
    - file: {{name: draft.md}}
steps: [$write]
"""

MIXED_WORKFLOW = """\
settings:
  dir: ./.plans/run
  agents:
    - agent:
        name: writer
        harness: codex
        model: gpt-6.2-sol
    - agent:
        name: unused
        harness: codex
        model: unused-model
    - agent:
        name: reviewer
        harness: opencode
        model: openrouter/vendor/model
        reasoning-level: high
        approval: user
write:
  type: interactive
  agent: writer
  initial_prompt: Write the draft.
  output:
    - file: {name: draft.md}
review:
  type: interactive
  agent: reviewer
  initial_prompt: Review the draft.
  skills: [grilling]
  input:
    - file: {name: draft.md}
  output:
    - file: {name: review.md, template: review.template}
finish:
  type: interactive
  agent: writer
  initial_prompt: Apply the review.
  input:
    - file: {name: review.md}
  output:
    - file: {name: final.md}
steps: [$write, $review, $finish]
"""

WRITE_DECLARED_OUTPUTS = """\
import json
import re
import sys
from pathlib import Path

for value in re.findall(r'^Input file: (.+)$', sys.argv[-1], re.M):
    assert Path(json.loads(value)).read_text() == 'Result from OpenCode'
for value in re.findall(r'^Write output file: (.+)$', sys.argv[-1], re.M):
    output = Path(json.loads(value))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('Draft from Codex', encoding='utf-8')
"""

OPENCODE_DOUBLE = """\
import json
import os
import re
import sys
from pathlib import Path

arguments = sys.argv[1:]
log = Path(os.environ['OPENCODE_FIXTURE_LOG'])
operations = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
entry = {'argv': arguments, 'cwd': os.getcwd()}
with log.open('a') as stream:
    print(json.dumps(entry), file=stream)

model = {'providerID': 'openrouter', 'id': 'vendor/model',
         'variants': [{'id': 'low'}, {'id': 'high'}]}
if arguments[:1] == ['api']:
    operation = arguments[1]
    if operation == 'model.default':
        value = None
    elif operation == 'model.list':
        if os.environ.get('OPENCODE_FIXTURE_BAD_METADATA'):
            print('malformed metadata')
            raise SystemExit
        value = [model]
    elif operation == 'config.get':
        print(json.dumps([{'type': 'document', 'info': {
            'model': {'providerID': 'openrouter', 'model': 'vendor/model'},
        }}]))
        raise SystemExit
    elif operation == 'skill.list':
        value = [] if os.environ.get('OPENCODE_FIXTURE_SKILL') == 'missing' else [{'id': 'grilling'}]
    elif operation == 'agent.list':
        denied = os.environ.get('OPENCODE_FIXTURE_SKILL') == 'denied' or Path('disable-opencode-skill').exists()
        effect = 'deny' if denied else 'ask'
        value = [{'id': 'build', 'mode': 'primary', 'hidden': False,
                  'permissions': [{'action': 'skill', 'resource': '*', 'effect': effect}]}]
    elif operation == 'session.create':
        if os.environ.get('OPENCODE_FIXTURE_EXIT') == 'launch':
            raise SystemExit(1)
        count = sum(item.get('argv', [])[:2] == ['api', 'session.create'] for item in operations)
        value = {'id': f'ses_fixture{count + 1}'}
    else:
        raise AssertionError(arguments)
    print(json.dumps({'data': value}))
    raise SystemExit

assert arguments[0] == '--session', arguments
assert sys.stdin.isatty() and sys.stdout.isatty()
with log.open('a') as stream:
    print(json.dumps({'launch': arguments[1], 'cwd': os.getcwd(),
                      'inline': os.environ.get('OPENCODE_CLI_CONFIG_CONTENT')}), file=stream)
mode = os.environ.get('OPENCODE_FIXTURE_EXIT', 'write')
if mode == 'nonzero':
    raise SystemExit(8)
if mode == 'missing' or (mode == 'retry' and arguments[1] == 'ses_fixture1'):
    raise SystemExit(0)
prompt = arguments[-1]
for value in re.findall(r'^Input file: (.+)$', prompt, re.M):
    assert Path(json.loads(value)).read_text() == 'Draft from Codex'
for value in re.findall(r'^Write output file: (.+)$', prompt, re.M):
    output = Path(json.loads(value))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('Result from OpenCode', encoding='utf-8')
"""


class MixedAgentsTestCase(InteractiveWorkflowTestCase):
    def install_opencode(self):
        binary = self.root / "bin" / "opencode"
        binary.parent.mkdir(exist_ok=True)
        binary.write_text(f"#!{sys.executable}\n{OPENCODE_DOUBLE}", encoding="utf-8")
        binary.chmod(0o755)

    def environment(self, **overrides):
        return {
            "PATH": str(self.root / "bin"),
            "OPENCODE_FIXTURE_LOG": str(self.root / "opencode.jsonl"),
            **overrides,
        }

    def records(self):
        path = self.root / "opencode.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def opencode_workflow(self, options="", *, skill=False):
        return OPENCODE_WORKFLOW.format(
            options=options, skills="  skills: [grilling]\n" if skill else "",
        )

    def run_cli(self, *arguments, **environment):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts" / "cli.py"), *arguments],
            cwd=self.root, env={**os.environ, **self.environment(**environment)},
            capture_output=True, text=True, timeout=15,
        )

    def run_terminal(self, *, cwd=None, command=None, **environment):
        pid, master = self.start_in_terminal(
            script="cli", cwd=cwd, command=command, environment=self.environment(**environment),
        )
        return self.wait_for_terminal_process(pid, master)


class AgentValidationTests(MixedAgentsTestCase):
    def test_bad_selectors_and_unsupported_options_fail_before_setup(self):
        for field in (
            "model: missing-provider", "model: openrouter/vendor/model#",
            "model: openrouter/vendor/model#high\n        reasoning-level: high",
            "mode: fast", "approval: auto_review",
        ):
            with self.subTest(field=field):
                self.write_workflow(self.opencode_workflow(f"        {field}\n"))
                result = self.run_cli()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(field.split(":")[0], result.stderr)
                self.assertFalse(self.database.exists())
                self.assertEqual(self.records(), [])

    def test_missing_tool_does_not_change_existing_database(self):
        self.assertEqual(self.run_script(script="setup").returncode, 0)
        before = self.database.read_bytes()
        self.write_workflow(self.opencode_workflow())
        result = self.run_cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("OpenCode", result.stderr)
        self.assertIn("installed", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)

    def test_unavailable_codex_model_and_default_model_effort_fail_before_steps(self):
        self.install_codex("raise AssertionError('foreground launch during metadata check')\n")
        for fields, error in (
            ("        model: fixture-gone\n", "fixture-gone"),
            ("        reasoning-level: high\n", "low"),
        ):
            with self.subTest(fields=fields):
                self.write_workflow(shared_interactive_workflow(fields))
                result = self.run_cli(CODEX_DEFAULT_MODEL="fixture-low-only")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("articulate_problem", result.stderr)
                self.assertIn("writer", result.stderr)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.database.exists())

    def test_unavailable_opencode_models_levels_and_skills_fail_before_steps(self):
        self.install_opencode()
        for options, skill, error in (
            ("        model: openrouter/vendor/missing\n", "", "vendor/missing"),
            ("        reasoning-level: max\n", "", "high"),
            ("", "missing", "grilling"),
            ("", "denied", "grilling"),
        ):
            with self.subTest(options=options, skill=skill):
                self.write_workflow(self.opencode_workflow(options, skill=bool(skill)))
                result = self.run_cli(OPENCODE_FIXTURE_SKILL=skill)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("writer", result.stderr)
                self.assertIn("write", result.stderr)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.database.exists())
        self.assertTrue(self.records())
        self.assertTrue(all(entry["argv"][:1] == ["api"] for entry in self.records()))
        self.assertNotIn("session.create", str(self.records()))

    def test_bad_metadata_identifies_the_step_and_agent_before_setup(self):
        self.install_opencode()
        self.write_workflow(self.opencode_workflow())
        result = self.run_cli(OPENCODE_FIXTURE_BAD_METADATA="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        for text in ("step write", "OpenCode", "malformed JSON", "agent 'writer'"):
            with self.subTest(text=text):
                self.assertIn(text, result.stderr)
        self.assertFalse(self.database.exists())
        self.assertNotIn("session.create", str(self.records()))


class MixedInteractiveTests(MixedAgentsTestCase):
    def test_mixed_workflow_runs_both_tools_with_shared_context_from_nested_directory(self):
        self.install_codex(WRITE_DECLARED_OUTPUTS)
        self.install_opencode()
        nested = self.root / "nested"
        nested.mkdir()
        self.database = nested / ".harness" / "db.sqlite3"
        self.write_workflow(MIXED_WORKFLOW, path="nested/workflow.yml")
        (nested / "review.template").write_text("Review using this template.")
        code, terminal = self.run_terminal(
            cwd=nested,
            OPENCODE_CLI_CONFIG_CONTENT='{"session":{/* keep options */"permissions":"autoaccept","sidebar":"hide",},}',
        )
        self.assertEqual(code, 0, terminal)
        self.assertIn("terminal Codex session", terminal)
        self.assertIn("terminal OpenCode session", terminal)
        self.assertIn("Workflow complete.", terminal)
        self.assertEqual((nested / ".plans/run/review.md").read_text(), "Result from OpenCode")
        self.assertTrue((nested / ".plans/run/final.md").is_file())
        records = self.records()
        creation = next(entry["argv"] for entry in records if entry.get("argv", [])[:2] == ["api", "session.create"])
        body = json.loads(creation[creation.index("--data") + 1])
        self.assertEqual(body["location"]["directory"], str(nested.resolve()))
        self.assertEqual(body["model"], {"providerID": "openrouter", "id": "vendor/model", "variant": "high"})
        self.assertNotIn("permissions", body)
        argv = next(entry["argv"] for entry in records if entry.get("argv", [])[:1] == ["--session"])
        self.assertEqual(argv[1:3], ["ses_fixture1", "--prompt"])
        for text in ("Review the draft.", "grilling", "Input file:", "Template file:", "Write output file:"):
            self.assertIn(text, argv[3])
        launch = next(entry for entry in records if "launch" in entry)
        self.assertEqual(launch["cwd"], str(nested.resolve()))
        self.assertEqual(json.loads(launch["inline"])["session"], {"permissions": "prompt", "sidebar": "hide"})
        self.assertNotIn("--auto", argv)
        self.assertEqual(len([entry for entry in records if "launch" in entry]), 1)

    def test_normal_exit_checks_outputs_and_can_retry_with_a_fresh_session(self):
        self.install_opencode()
        self.write_workflow(self.opencode_workflow("        model: openrouter/vendor/model#high\n"))
        pid, master = self.start_in_terminal(script="cli", environment=self.environment(OPENCODE_FIXTURE_EXIT="retry"))
        self.wait_for_terminal_text(master, "Retry from step")
        os.write(master, b"r\n")
        code, terminal = self.wait_for_terminal_process(pid, master)
        self.assertEqual(code, 0, terminal)
        (run_id,), = self.database_rows("SELECT run_id FROM workflow_run")
        history = self.run_cli("history", run_id)
        self.assertEqual(history.returncode, 0, history.stderr)
        self.assertIn("ses_fixture1", history.stdout)
        self.assertIn("ses_fixture2", history.stdout)
        self.assertEqual(self.database_rows("SELECT count(*) FROM event WHERE name='InteractiveLaunchFinished'"), [(2,)])
        operations = [entry.get("argv", [])[:2] for entry in self.records()]
        self.assertNotIn(["api", "session.active"], operations)

    def test_opencode_receives_accepted_missing_input_as_context(self):
        self.install_codex(
            "from pathlib import Path\nif not Path('.plans/run/review.md').is_file():\n    raise SystemExit(0)\n"
            + WRITE_DECLARED_OUTPUTS,
        )
        self.install_opencode()
        self.write_workflow(MIXED_WORKFLOW)
        (self.root / "review.template").write_text("Review guide")
        pid, master = self.start_in_terminal(script="cli", environment=self.environment())
        self.wait_for_terminal_text(master, "resume without selected items")
        os.write(master, b"s\n")
        code, terminal = self.wait_for_terminal_process(pid, master)
        self.assertEqual(code, 0, terminal)
        arguments = next(entry["argv"] for entry in self.records() if entry.get("argv", [])[:1] == ["--session"])
        self.assertIn("Accepted missing input: file: draft.md", arguments[-1])

    def test_launch_rechecks_a_skill_denied_after_startup(self):
        self.install_codex(WRITE_DECLARED_OUTPUTS + "\nPath('disable-opencode-skill').touch()\n")
        self.install_opencode()
        self.write_workflow(MIXED_WORKFLOW)
        (self.root / "review.template").write_text("Review guide")
        code, terminal = self.run_terminal()
        self.assertEqual(code, 1, terminal)
        self.assertIn("step review: OpenCode skill 'grilling' is denied", terminal)
        self.assertNotIn("session.create", str(self.records()))
        self.assertEqual(self.database_rows(
            "SELECT step_index, status, error_category, origin_id IS NOT NULL FROM worklog "
            "WHERE record_kind = 'step_status' AND status != 'running' ORDER BY id",
        ), [(1, "succeeded", None, 1), (2, "failed", "opencode_start_failed", 1)])

    def test_launch_error_and_nonzero_exit_use_normal_step_failure(self):
        self.install_opencode()
        self.write_workflow(self.opencode_workflow())
        for mode, category in (("launch", "opencode_start_failed"), ("nonzero", "opencode_exit_nonzero")):
            with self.subTest(mode=mode):
                code, terminal = self.run_terminal(OPENCODE_FIXTURE_EXIT=mode)
                self.assertEqual(code, 1, terminal)
                self.assertIn(category, terminal)
                status, duration = self.database_rows(
                    "SELECT status, duration_ns FROM worklog WHERE error_category = ?", (category,),
                )[0]
                self.assertEqual(status, "failed")
                self.assertGreater(duration, 0)

    def test_list_session_never_queries_agent_tools(self):
        self.install_opencode()
        self.write_workflow(self.opencode_workflow())
        result = self.run_cli()
        self.assertEqual(result.returncode, 130, result.stderr)
        before = self.records()
        (self.root / "bin/opencode").unlink()
        listed = self.run_cli("list", "session")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        (run_id,), = self.database_rows("SELECT run_id FROM workflow_run")
        self.assertIn(run_id, listed.stdout)
        self.assertEqual(self.records(), before)

    @unittest.skipUnless(os.environ.get("HARNESS_INSTALL_E2E") == "1", "set HARNESS_INSTALL_E2E=1")
    def test_installed_command_runs_mixed_workflow_after_source_deletion(self):
        source = self.root / "checkout"
        source.mkdir()
        for directory in ("scripts", "examples"):
            shutil.copytree(PROJECT / directory, source / directory)
        for name in ("pyproject.toml", "install.sh", "LICENSE"):
            shutil.copy2(PROJECT / name, source / name)
        home = self.root / "user"
        home.mkdir()
        install = subprocess.run(
            [str(source / "install.sh")], cwd=self.root, env={**os.environ, "HOME": str(home), "PYTHON": sys.executable},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(install.returncode, 0, install.stderr)
        shutil.rmtree(source)
        self.install_codex(WRITE_DECLARED_OUTPUTS)
        self.install_opencode()
        self.write_workflow(MIXED_WORKFLOW)
        (self.root / "review.template").write_text("Review guide")
        command = [str(home / ".local/bin/harness")]
        code, terminal = self.run_terminal(command=command)
        self.assertEqual(code, 0, terminal)
        self.assertIn("Workflow complete.", terminal)
