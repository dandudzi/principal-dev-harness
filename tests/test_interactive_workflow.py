import fcntl
import json
import os
import pty
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import unittest
from contextlib import closing
from hashlib import sha256

from agent_fixtures import STARTER_OPENCODE_MODEL, install_codex_fixture, install_opencode_fixture
from test_workflow import PROJECT, WorkflowTestCase


WORK_SETTINGS = """\
settings:
  work-name: {type: mandatory}
  issue-key: {type: optional}
  dir: ./.plans/{work-name}
work_settings:
  type: command_line_input
  input: [work-name, issue-key]
"""

INTERACTIVE = """\
articulate_problem:
  type: interactive
  harness: codex
  initial_prompt: Write the requested problem definition.
  output:
    - file:
        name: problem_definition.md
        template: problem_definition.md.template
"""

SHARED_WORK_SETTINGS = WORK_SETTINGS.replace(
    "  dir: ./.plans/{work-name}\n",
    """\
  dir: ./.plans/{work-name}
  agents:
    - agent:
        name: writer
        harness: codex
        model: gpt-6.2-sol
        reasoning-level: high
        mode: fast
        approval: auto_review
""",
)

SHARED_INTERACTIVE = INTERACTIVE.replace("  harness: codex\n", "  agent: writer\n")


def shared_interactive_workflow(agent_fields="", *, approval=None):
    approval_line = f"        approval: {approval}\n" if approval is not None else ""
    return f"""\
settings:
  dir: ./.plans/review
  agents:
    - agent:
        name: writer
        harness: codex
{agent_fields}{approval_line}articulate_problem:
  type: interactive
  agent: writer
  initial_prompt: Write the requested problem definition.
  output:
    - file: {{name: problem_definition.md}}
steps: [$articulate_problem]
"""




class InteractiveWorkflowTestCase(WorkflowTestCase):
    def install_codex(self, body, *, custom_metadata=False):
        return install_codex_fixture(self.root / "bin", body, custom_metadata=custom_metadata)

    def run_script(self, *arguments, script="main", answers="", cwd=None, environment=None):
        path = os.pathsep.join((str(self.root / "bin"), os.environ["PATH"]))
        return super().run_script(
            *arguments, script=script, answers=answers, cwd=cwd,
            environment={"PATH": path, **(environment or {})},
        )

    def start_in_terminal(self, *arguments, script="main", environment=None, cwd=None, command=None):
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(cwd or self.root)
            child_environment = os.environ.copy()
            child_environment["PATH"] = str(self.root / "bin")
            child_environment.update(environment or {})
            if command is None:
                command = [sys.executable, str(self.root / "scripts" / f"{script}.py")]
            os.execvpe(command[0], [*command, *arguments], child_environment)
        return pid, master

    def wait_for_terminal_process(self, pid, master):
        output = bytearray()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.05)
            if readable:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    pass
            finished, status = os.waitpid(pid, os.WNOHANG)
            if finished:
                os.close(master)
                return os.waitstatus_to_exitcode(status), output.decode(errors="replace")
        os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
        os.close(master)
        self.fail(f"terminal workflow did not finish: {os.waitstatus_to_exitcode(status)}")

    def wait_for_path(self, path, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists():
                return
            if os.waitpid(pid, os.WNOHANG)[0]:
                self.fail(f"terminal workflow ended before creating {path}")
            time.sleep(0.02)
        self.fail(f"terminal workflow did not create {path}")

    def wait_for_terminal_text(self, master, text):
        """Read a PTY until its terminal workflow shows a decision prompt."""
        output = bytearray()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.05)
            if readable:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    pass
            decoded = output.decode(errors="replace")
            if text in decoded:
                return decoded
        self.fail(f"terminal workflow did not show {text!r}: {output.decode(errors='replace')}")

    def replace_database_with_schema_seven_copy(self):
        """Copy the current run into a database with the original v7 schema."""
        legacy = self.database.with_name("db-v7.sqlite3")
        migrations = self.root / "scripts" / "migrations"
        with closing(sqlite3.connect(self.database)) as source, closing(sqlite3.connect(legacy)) as target:
            target.execute("PRAGMA foreign_keys = OFF")
            for migration in sorted(migrations.glob("000[1-7]_migration.sql")):
                target.executescript(migration.read_text(encoding="utf-8"))
            target.execute("PRAGMA user_version = 7")
            target_tables = {
                row[0] for row in target.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            for table in target_tables - {"run_diagnostic", "sqlite_sequence"}:
                source_columns = {
                    row[1] for row in source.execute(f"PRAGMA table_info({table})")
                }
                columns = [row[1] for row in target.execute(f"PRAGMA table_info({table})") if row[1] in source_columns]
                if not columns:
                    continue
                names = ", ".join(columns)
                source_query = f"SELECT {names} FROM {table}"
                if table == "worklog":
                    source_query += " WHERE record_kind = 'step_status'"
                rows = source.execute(source_query).fetchall()
                if rows:
                    placeholders = ", ".join("?" for _ in columns)
                    target.executemany(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", rows)
            diagnostics = source.execute("""
                SELECT diagnostic_source_id, run_id, step_index, attempt, changed_at,
                       diagnostic_stage, diagnostic_result, diagnostic_process_id,
                       diagnostic_agent_pid, diagnostic_exit_code, diagnostic_lock_path
                FROM worklog WHERE record_kind = 'handoff_diagnostic' ORDER BY id
            """).fetchall()
            target.executemany("""
                INSERT INTO run_diagnostic (
                    id, run_id, step_index, attempt, occurred_at, stage, result,
                    process_id, codex_pid, exit_code, lock_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, diagnostics)
            target.commit()
        os.replace(legacy, self.database)


@unittest.skipUnless(os.environ.get("HARNESS_INSTALL_E2E") == "1", "set HARNESS_INSTALL_E2E=1 for local install checks")
class InstalledWorkflowTests(InteractiveWorkflowTestCase):
    def test_installed_starter_survives_source_deletion_and_same_version_reinstall(self):
        source = self.root / "source checkout"
        source.mkdir()
        for directory in ("scripts", "examples", "completions"):
            shutil.copytree(PROJECT / directory, source / directory, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("install.sh", "pyproject.toml", "LICENSE"):
            shutil.copy2(PROJECT / name, source / name)
        with (source / "pyproject.toml").open("rb") as metadata:
            version = tomllib.load(metadata)["project"]["version"]
        archive = shutil.make_archive(str(self.root / "source"), "zip", self.root, source.name)
        extracted = self.root / "extracted"
        shutil.unpack_archive(archive, extracted)
        archived_source = extracted / source.name
        (archived_source / "install.sh").chmod(0o755)

        home = self.root / "test user"
        home.mkdir()
        project = self.root / "project"
        project.mkdir()
        self.database = project / ".harness" / "db.sqlite3"
        codex_arguments = self.root / "installed-codex-arguments.jsonl"
        command = home / ".local" / "bin" / "harness"
        environment = dict(
            os.environ, HOME=str(home), PYTHON=sys.executable,
            XDG_DATA_HOME=str(home / ".local/share"), BASH_COMPLETION_USER_DIR="", ZSH="", ZSH_CUSTOM="",
        )
        codex = self.install_codex("""\
import json
import os
import re
import sys
from pathlib import Path

if 'app-server' in sys.argv[1:]:
    for line in sys.stdin:
        request = json.loads(line)
        if request['method'] == 'initialize':
            print(json.dumps({
                'jsonrpc': '2.0', 'id': request['id'], 'result': {},
            }), flush=True)
            continue
        if request['method'] == 'model/list':
            print(json.dumps({'id': request['id'], 'result': {'data': [{
                'id': 'gpt-6.2-sol', 'model': 'gpt-6.2-sol', 'isDefault': True,
                'supportedReasoningEfforts': [{'reasoningEffort': 'high'}],
            }]}}), flush=True)
            continue
        if request['method'] != 'skills/list':
            continue
        print(json.dumps({
            'jsonrpc': '2.0', 'id': request['id'],
            'result': {'data': [{
                'cwd': os.getcwd(), 'skills': [{'name': 'grilling', 'enabled': True}], 'errors': [],
            }]},
        }), flush=True)
    raise SystemExit

with Path(os.environ['CODEX_ARGUMENTS']).open('a', encoding='utf-8') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
paths = [json.loads(value) for value in re.findall(r'^Write output file: (.+)$', sys.argv[-1], re.M)]
assert paths
for value in paths:
    output = Path(value)
    assert output.parent.parent.parent == Path.cwd()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('Defined problem', encoding='utf-8')
""", custom_metadata=True)
        environment["PATH"] = os.pathsep.join((str(codex.parent), str(command.parent), os.environ["PATH"]))
        environment["CODEX_ARGUMENTS"] = str(codex_arguments)
        install_opencode_fixture(codex.parent, model=STARTER_OPENCODE_MODEL)
        environment["OPENCODE_FIXTURE_LOG"] = str(self.root / "opencode.jsonl")

        def run(*arguments, answer=""):
            return subprocess.run(
                arguments, cwd=project, env=environment, input=answer, capture_output=True, text=True, timeout=60,
            )

        installed = run(str(source / "install.sh"))
        self.assertEqual(installed.returncode, 0, installed.stderr)
        shutil.rmtree(source)
        self.assertEqual(run(str(command), "--version").stdout.strip(), version)
        started = run(str(command), "init")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual({file.name for file in project.iterdir()}, {"workflow.yml", ".gitignore"})
        paused = run(str(command), "run", "--set", "work-name=review")
        self.assertEqual(paused.returncode, 130, paused.stderr)
        run_id = paused.stdout.strip()
        listed = run(str(command), "list", "session")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(run_id, listed.stdout)
        previous_install = command.resolve()

        replaced = run(str(archived_source / "install.sh"), answer="yes\n")
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        self.assertNotEqual(command.resolve(), previous_install)
        shutil.rmtree(extracted)
        self.assertEqual(run(str(command), "--version").stdout.strip(), version)
        zsh_completion = home / ".local/share/zsh/site-functions/_harness"
        self.assertTrue(zsh_completion.is_file())
        bash_completion = home / ".local/share/bash-completion/completions/harness.bash"
        self.assertTrue(bash_completion.is_file())

        pid, terminal = self.start_in_terminal(
            "resume", run_id, command=[str(command)], cwd=project, environment=environment,
        )
        exit_code, output = self.wait_for_terminal_process(pid, terminal)
        self.assertEqual(exit_code, 0, output)
        self.assertIn("Workflow complete.", output)
        self.assertNotIn("[2/4] work_settings started", output)
        self.assertEqual((project / ".plans/review/articulated_problem.md").read_text(), "Result from OpenCode")
        self.assertEqual((project / ".plans/review/problem_definition.md").read_text(), "Defined problem")
        launches = [json.loads(line) for line in codex_arguments.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][:-1], [
            "--model", "gpt-6.2-sol",
            "-c", 'model_reasoning_effort="high"',
            "-c", 'service_tier="fast"',
            "-c", 'approvals_reviewer="auto_review"',
            "--",
        ])
        self.assertIn("$grilling", launches[0][-1])
        self.assertEqual(self.rows()[run_id], {"work-name": "review", "dir": "./.plans/review"})
        self.assertEqual(self.database_rows("SELECT run_id, status, harness_version FROM workflow_run"), [
            (run_id, "succeeded", version),
        ])


class WorkflowValidationTests(InteractiveWorkflowTestCase):
    def assert_shared_agent_rejected_before_setup(self, contents):
        marker = self.root / "codex-started"
        self.install_codex(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        self.write_workflow(contents)

        result = self.run_script()

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.database.exists())
        self.assertFalse(marker.exists())

    def test_two_interactive_steps_can_reference_the_same_named_agent(self):
        self.write_workflow("""\
settings:
  dir: ./.plans/review
  agents:
    - agent:
        name: writer
        harness: codex
articulate_problem:
  type: interactive
  agent: writer
  initial_prompt: Write the problem definition.
  output:
    - file: {name: problem_definition.md}
review:
  type: interactive
  agent: writer
  initial_prompt: Review the problem definition.
  output:
    - file: {name: review.md}
steps: [$articulate_problem, $review]
""")

        result = self.run_script(script="validate_workflow")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.database.exists())

    def test_malformed_agent_definitions_and_duplicate_names_fail_before_database_setup(self):
        for agents in (
            "[{}]",
            "[{agent: {name: '', harness: codex}}]",
            "[{agent: {name: writer, harness: other}}]",
            "[{agent: {name: writer, harness: codex}}, {agent: {name: writer, harness: codex}}]",
        ):
            with self.subTest(agents=agents):
                self.assert_shared_agent_rejected_before_setup(f"""\
settings:
  dir: ./.plans/review
  agents: {agents}
steps: []
""")

    def test_invalid_shared_agent_selection_or_harness_stops_before_codex(self):
        base = """\
settings:
  dir: ./.plans/review
  agents:
    - agent: {{name: writer, harness: codex}}
articulate_problem:
  type: interactive
{selection}  initial_prompt: Write the requested problem definition.
  output:
    - file: {{name: problem_definition.md}}
steps: [$articulate_problem]
"""
        for selection in (
            "",
            "  agent: missing\n",
            "  harness: other\n  agent: writer\n",
            "  agent: writer\n  model: gpt-6.2-sol\n",
        ):
            with self.subTest(selection=selection):
                self.assert_shared_agent_rejected_before_setup(base.format(selection=selection))

    def test_agent_definitions_cannot_be_collected_or_set_as_run_inputs(self):
        definitions = """\
  agents:
    - agent: {name: writer, harness: codex}
"""
        self.write_workflow(f"""\
settings:
  dir: ./.plans/review
{definitions}collect: {{type: command_line_input, input: [agents]}}
steps: [$collect]
""")
        collected = self.run_script(answers="writer\n")
        self.assertNotEqual(collected.returncode, 0)
        self.assertFalse(self.database.exists())

        self.write_workflow(f"""\
settings:
  dir: ./.plans/review
{definitions}collect: {{type: command_line_input, input: []}}
steps: [$collect]
""")
        supplied = self.run_script("--set", "agents=writer")
        self.assertNotEqual(supplied.returncode, 0)
        self.assertFalse(self.database.exists())

    def test_legacy_inline_codex_with_explicit_default_agent_accepts_agents_input(self):
        self.install_codex("pass\n")
        self.write_workflow("""\
settings:
  dir: ./.plans/review
  agents: {type: mandatory}
work_settings: {type: command_line_input, input: [agents]}
articulate_problem:
  type: interactive
  harness: codex
  agent: default
  initial_prompt: Write the requested problem definition.
  output:
    - file: {name: problem_definition.md}
steps: [$work_settings, $articulate_problem]
""")

        result = self.run_script(answers="writer\n")

        self.assertEqual(result.returncode, 130, result.stderr)
        [(run_id,)] = self.database_rows("SELECT run_id FROM workflow_run")
        self.assertEqual(self.rows()[run_id]["agents"], "writer")

    def test_legacy_string_setting_named_agents_still_resolves(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  agents: team-{work-name}
input: {type: command_line_input, input: [work-name]}
steps: [$input]
""")

        result = self.run_script(answers="review\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        [(run_id,)] = self.database_rows("SELECT run_id FROM workflow_run")
        self.assertEqual(self.rows()[run_id]["agents"], "team-review")

    def test_malformed_model_and_reasoning_level_fail_before_database_setup(self):
        for field, value in (
            ("model", "''"), ("model", "'gpt 6'"), ("model", "'-gpt-6.2-sol'"), ("model", "3"),
            ("reasoning-level", "''"), ("reasoning-level", "'very high'"), ("reasoning-level", "3"),
        ):
            with self.subTest(field=field, value=value):
                self.assert_shared_agent_rejected_before_setup(f"""\
settings:
  dir: ./.plans/review
  agents:
    - agent:
        name: writer
        harness: codex
        {field}: {value}
steps: []
""")

    def test_interactive_steps_reject_agent_options(self):
        for field, value in (
            ("harness", "codex"), ("model", "gpt-6.2-sol"), ("reasoning-level", "high"),
            ("mode", "fast"), ("approval", "auto_review"),
        ):
            with self.subTest(field=field, configuration="shared"):
                self.assert_shared_agent_rejected_before_setup(f"""\
settings:
  dir: ./.plans/review
  agents:
    - agent: {{name: writer, harness: codex}}
articulate_problem:
  type: interactive
  agent: writer
  {field}: {value}
  initial_prompt: Write the requested problem definition.
  output:
    - file: {{name: problem_definition.md}}
steps: [$articulate_problem]
""")
            if field != "harness":
                with self.subTest(field=field, configuration="legacy"):
                    interactive = INTERACTIVE.replace(
                        "  harness: codex\n", f"  harness: codex\n  {field}: {value}\n",
                    )
                    self.assert_shared_agent_rejected_before_setup(
                        WORK_SETTINGS + interactive + "steps: [$work_settings, $articulate_problem]\n",
                    )

    def test_invalid_mode_and_approval_values_fail_before_database_setup(self):
        for field, value in (
            ("mode", "null"), ("mode", "''"), ("mode", "2"), ("mode", "slow"),
            ("approval", "null"), ("approval", "''"), ("approval", "2"), ("approval", "manual"),
        ):
            with self.subTest(field=field, value=value):
                self.assert_shared_agent_rejected_before_setup(f"""\
settings:
  dir: ./.plans/review
  agents:
    - agent:
        name: writer
        harness: codex
        {field}: {value}
steps: []
""")

    def test_known_builtin_types_need_no_script_and_custom_types_still_require_one(self):
        for contents, expected_status in (
            (
                "settings: {}\ninput: {type: command_line_input, input: []}\nsteps: [$input]\n",
                0,
            ),
            (
                "settings: {}\nreview: {type: plain}\nsteps: [$review]\n",
                1,
            ),
        ):
            with self.subTest(contents=contents):
                self.write_workflow(contents)
                result = self.run_script(script="validate_workflow")

                self.assertEqual(result.returncode, expected_status, result.stderr)
                if expected_status:
                    self.assertIn("review", result.stderr)

    def test_explicit_builtin_script_uses_its_own_validation(self):
        (self.root / "scripts" / "rejecting_input.py").write_text("""\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        raise ValueError('selected explicit script')

    def run(self, context, config):
        return context
""", encoding="utf-8")
        self.write_workflow("""\
settings: {}
input:
  type: command_line_input
  script_path: scripts/rejecting_input.py
  input: []
steps: [$input]
""")

        result = self.run_script(script="validate_workflow")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("input", result.stderr)

    def test_explicit_custom_interactive_script_does_not_require_builtin_fields(self):
        self.write_workflow("""\
settings: {}
review:
  type: interactive
  script_path: scripts/probe.py
  label: custom
steps: [$review]
""")

        result = self.run_script(script="validate_workflow")

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_interactive_configuration_stops_before_database_or_codex(self):
        marker = self.root / "codex-started"
        self.install_codex(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        self.write_workflow(WORK_SETTINGS + """\
articulate_problem:
  type: interactive
  harness: other
  initial_prompt: ''
  output: []
steps: [$work_settings, $articulate_problem]
""")

        result = self.run_script("--set", "work-name=review")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("articulate_problem", result.stderr)
        self.assertFalse(self.database.exists())
        self.assertFalse(marker.exists())

    def test_template_resolves_from_workflow_and_missing_template_is_invalid(self):
        templates = self.root / "templates"
        templates.mkdir()
        (templates / "problem.md").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE.replace(
            "problem_definition.md.template", "templates/problem.md"
        ) + "steps: [$work_settings, $articulate_problem]\n")

        valid = self.run_script(script="validate_workflow")

        self.assertEqual(valid.returncode, 0, valid.stderr)
        (templates / "problem.md").unlink()
        invalid = self.run_script(script="validate_workflow")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("template", invalid.stderr)

    def test_interactive_output_template_is_optional_with_a_literal_directory(self):
        self.write_workflow("""\
settings:
  dir: ./.plans/review
articulate_problem:
  type: interactive
  harness: codex
  initial_prompt: Write the requested problem definition.
  output:
    - file: {name: problem_definition.md}
steps: [$articulate_problem]
""")

        result = self.run_script(script="validate_workflow")

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_directory_setting_has_one_earlier_input_source(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  dir: ./.plans/{work-name}
first: {type: command_line_input, input: [work-name]}
second: {type: command_line_input, input: [work-name]}
steps: [$first, $second]
""")

        result = self.run_script(script="validate_workflow")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("work-name", result.stderr)
        self.assertIn("first", result.stderr)
        self.assertIn("second", result.stderr)

    def test_directory_declaration_requires_a_nonblank_resolvable_relative_path(self):
        for directory in ("", "   ", "./.plans/{unknown}"):
            with self.subTest(directory=directory):
                self.write_workflow(f"""\
settings:
  dir: {directory!r}
input: {{type: command_line_input, input: []}}
steps: [$input]
""")
                result = self.run_script(script="validate_workflow")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("dir", result.stderr)


class CommandLineInputTests(InteractiveWorkflowTestCase):
    def test_builtin_input_without_script_path_collects_settings_in_one_row(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  issue-key: {type: optional}
  dir: ./.plans/{work-name}
work_settings:
  type: command_line_input
  input: [work-name, issue-key]
steps: [$work_settings]
""")

        result = self.run_script(answers="review\nABC-123\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        self.assertEqual(
            self.rows()[run_id],
            {"work-name": "review", "issue-key": "ABC-123", "dir": "./.plans/review"},
        )

    def test_later_builtin_input_overwrites_an_ordinary_setting_and_keeps_one_row(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  title: {type: mandatory}
  dir: ./.plans/{work-name}
work_settings: {type: command_line_input, input: [work-name, title]}
replace_title: {type: command_line_input, input: [title]}
steps: [$work_settings, $replace_title]
""")

        result = self.run_script(answers="review\nfirst\nsecond\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        self.assertEqual(
            self.rows()[run_id],
            {"work-name": "review", "title": "second", "dir": "./.plans/review"},
        )
        self.assertEqual(self.database_rows("SELECT count(*) FROM run_settings"), [(1,)])

    def test_failed_later_settings_write_keeps_previous_settings_and_step_count(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  title: {type: mandatory}
  dir: ./.plans/{work-name}
work_settings: {type: command_line_input, input: [work-name]}
block:
  type: plain
  script_path: scripts/trigger.py
  sql: >-
    CREATE TRIGGER reject_settings BEFORE UPDATE ON run_settings
    BEGIN SELECT RAISE(FAIL, 'settings blocked'); END
replace_title: {type: command_line_input, input: [title]}
steps: [$work_settings, $block, $replace_title]
""")

        result = self.run_script(answers="review\nnew title\n")

        self.assertEqual(result.returncode, 1)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        self.assertEqual(self.rows()[run_id], {"work-name": "review", "dir": "./.plans/review"})
        self.assertEqual(
            self.database_rows("SELECT completed_steps FROM workflow_run_state WHERE run_id = ?", (run_id,)),
            [(2,)],
        )


class WorkSettingsTests(InteractiveWorkflowTestCase):
    def test_work_settings_builtin_persists_resolved_directory_and_optional_input(self):
        self.write_workflow(WORK_SETTINGS + "steps: [$work_settings]\n")

        result = self.run_script(answers="review\nABC-123\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        self.assertEqual(
            self.rows()[run_id],
            {"work-name": "review", "issue-key": "ABC-123", "dir": "./.plans/review"},
        )


class InteractiveStepTests(InteractiveWorkflowTestCase):
    def codex_arguments_for_shared_agent(self, agent_fields="", *, approval=None):
        arguments = self.root / "codex-arguments.json"
        self.install_codex("""\
import json
import os
import sys
from pathlib import Path
Path(os.environ['CODEX_ARGUMENTS']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')
path = Path('.plans/review/problem_definition.md')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text('Defined problem', encoding='utf-8')
""")
        self.write_workflow(shared_interactive_workflow(agent_fields, approval=approval))

        pid, master = self.start_in_terminal(environment={"CODEX_ARGUMENTS": str(arguments)})
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
        return json.loads(arguments.read_text(encoding="utf-8"))

    def test_codex_receives_each_configured_agent_option_before_the_prompt(self):
        command = self.codex_arguments_for_shared_agent("""\
        model: gpt-6.2-sol
        reasoning-level: high
        mode: fast
""", approval="auto_review")

        self.assertEqual(command[:-1], [
            "--model", "gpt-6.2-sol",
            "-c", 'model_reasoning_effort="high"',
            "-c", 'service_tier="fast"',
            "-c", 'approvals_reviewer="auto_review"',
            "--",
        ])
        self.assertIn("Write the requested problem definition.", command[-1])

        reasoning_level = 'custom"level\\one'
        command = self.codex_arguments_for_shared_agent(f"        reasoning-level: '{reasoning_level}'\n")
        self.assertEqual(len(command), 4)
        self.assertEqual((command[0], command[2]), ("-c", "--"))
        self.assertEqual(tomllib.loads(command[1]), {"model_reasoning_effort": reasoning_level})

    def test_omitted_agent_options_leave_codex_launch_options_unset(self):
        command = self.codex_arguments_for_shared_agent()

        self.assertEqual(command[0], "--")
        self.assertNotIn("--model", command)
        self.assertNotIn("-c", command)

        options = {
            "model": ("        model: gpt-6.2-sol\n", "--model"),
            "reasoning-level": ("        reasoning-level: high\n", 'model_reasoning_effort="high"'),
            "mode": ("        mode: fast\n", 'service_tier="fast"'),
            "approval": ("", 'approvals_reviewer="auto_review"'),
        }
        for omitted, (_, missing) in options.items():
            fields = "".join(value for name, (value, _) in options.items() if name != omitted)
            configured = self.codex_arguments_for_shared_agent(
                fields, approval=None if omitted == "approval" else "auto_review",
            )
            with self.subTest(omitted=omitted):
                self.assertNotIn(missing, configured)
                for name, (_, expected) in options.items():
                    if name != omitted:
                        self.assertIn(expected, configured)

    def test_auto_and_user_review_change_only_the_codex_reviewer_setting(self):
        agent_fields = """\
        model: gpt-6.2-sol
        reasoning-level: high
        mode: fast
"""
        auto = self.codex_arguments_for_shared_agent(agent_fields, approval="auto_review")
        user = self.codex_arguments_for_shared_agent(agent_fields, approval="user")

        def without_reviewer(command):
            return [value for value in command if not value.startswith('approvals_reviewer=')]

        self.assertEqual(without_reviewer(auto), without_reviewer(user))
        self.assertIn('approvals_reviewer="auto_review"', auto)
        self.assertIn('approvals_reviewer="user"', user)

    def test_terminal_handoff_runs_codex_then_applies_its_exit_event_once(self):
        project = self.root / "target-project"
        project.mkdir()
        self.database = project / ".harness" / "db.sqlite3"
        started = self.root / "codex-started"
        release = self.root / "codex-release"
        self.install_codex(f"""\
from pathlib import Path
import os
import time
root = Path.cwd()
Path(os.environ['CODEX_STARTED']).touch()
while not Path(os.environ['CODEX_RELEASE']).exists():
    time.sleep(0.01)
(root / '.plans/review/problem_definition.md').parent.mkdir(parents=True, exist_ok=True)
(root / '.plans/review/problem_definition.md').write_text('Defined problem', encoding='utf-8')
""")
        (project / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(
            WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n",
            "target-project/workflow.yml",
        )

        pid, master = self.start_in_terminal(
            "--set", "work-name=review",
            environment={"CODEX_STARTED": str(started), "CODEX_RELEASE": str(release)},
            cwd=project,
        )
        self.wait_for_path(started, pid)
        handoff = self.database_rows(
            "SELECT step_index, attempt, phase FROM workflow_interactive_handoff"
        )
        self.assertEqual(handoff, [(2, 1, "launched")])
        self.assertEqual(
            self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(1,)]
        )
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        history = self.run_script(run_id, script="run_history", cwd=project)
        self.assertEqual(history.returncode, 0, history.stderr)
        self.assertIn("Interactive handoff: launched", history.stdout)

        release.touch()
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
        self.assertTrue((project / ".plans/review/problem_definition.md").is_file())
        self.assertEqual(self.database_rows("SELECT * FROM workflow_interactive_handoff"), [])
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(2,)])
        self.assertEqual(
            self.database_rows(
                "SELECT status, origin_id IS NOT NULL FROM worklog "
                "WHERE step_index = 2 AND status = 'succeeded'"
            ),
            [("succeeded", 1)],
        )
        self.assertEqual(
            self.database_rows(
                "SELECT event.type, event.name FROM event JOIN worklog ON worklog.origin_id = event.id "
                "WHERE worklog.step_index = 2 AND worklog.status = 'succeeded'"
            ),
            [("IntegrationEvent", "InteractiveLaunchFinished")],
        )

    def test_resume_finishes_while_a_codex_child_still_has_the_lock_descriptor(self):
        self.addCleanup((self.root / "release-child").touch)
        self.install_codex("""\
from pathlib import Path
import subprocess
import sys

Path('.plans/review/problem_definition.md').write_text('Defined problem', encoding='utf-8')
child = subprocess.Popen(
    [sys.executable, '-c', '''
from pathlib import Path
import time

release = Path.cwd() / 'release-child'
deadline = time.monotonic() + 10
while release.parent.is_dir() and not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
'''],
    close_fds=False, start_new_session=True, stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
Path('background-child.pid').write_text(str(child.pid), encoding='utf-8')
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal("--set", "work-name=review")
        exit_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(exit_code, 0, terminal)
        self.assertIn("Workflow complete.", terminal)
        child_pid = int((self.root / "background-child.pid").read_text(encoding="utf-8"))
        os.kill(child_pid, 0)
        self.assertEqual(
            self.database_rows("SELECT status FROM worklog WHERE step_index = 2 AND status != 'running'"),
            [("succeeded",)],
        )

    def test_history_explains_blocked_automatic_resume_and_list_shows_pending_after_unlock(self):
        self.install_codex("""\
import os
from pathlib import Path

Path('codex.pid').write_text(str(os.getpid()), encoding='utf-8')
Path('.plans/review/problem_definition.md').write_text('Defined problem', encoding='utf-8')
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
        # Stop just before the real resume entry point so another process can take the guard.
        resume_script = self.root / "scripts" / "resume_workflow.py"
        resume_script.rename(resume_script.with_name("resume_implementation.py"))
        resume_script.write_text("""\
import time
from pathlib import Path

from resume_implementation import main

Path('resume-ready').touch()
deadline = time.monotonic() + 5
while not Path('resume-release').exists():
    if time.monotonic() >= deadline:
        raise SystemExit('Test did not release resume')
    time.sleep(0.01)
main()
""", encoding="utf-8")
        pid, master = self.start_in_terminal("--set", "work-name=review")
        self.wait_for_path(self.root / "resume-ready", pid)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        codex_pid = int((self.root / "codex.pid").read_text(encoding="utf-8"))
        lock_path = self.database.with_name(".db.sqlite3.locks") / (
            f"interactive-{sha256(run_id.encode()).hexdigest()}"
        )

        with lock_path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.root / "resume-release").touch()
            exit_code, terminal = self.wait_for_terminal_process(pid, master)
            self.assertEqual(exit_code, 1, terminal)
            self.assertIn("Interactive workflow run is active.", terminal)

            history = self.run_script("history", run_id, script="cli")
            self.assertEqual(history.returncode, 0, history.stderr)
            messages = [
                "Codex exited with code 0.",
                "Codex result saved.",
                "Automatic resume started.",
                "Continuation stopped: Interactive workflow run is active.",
            ]
            offsets = [history.stdout.index(message) for message in messages]
            self.assertEqual(offsets, sorted(offsets), history.stdout)
            self.assertIn(f"Lock: {lock_path.resolve()}", history.stdout)
            self.assertIn(f"requesting PID: {pid}", history.stdout)
            self.assertIn(f"Codex PID: {codex_pid}", history.stdout)

            active = self.run_script("list", "session", script="cli")
            self.assertEqual(active.returncode, 0, active.stderr)
            self.assertNotIn(run_id, active.stdout)

        pending = self.run_script("list", "session", script="cli")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn(run_id, pending.stdout)
        self.assertIn("resume pending", pending.stdout)
        # The pending label also works on a real schema-seven database.
        self.replace_database_with_schema_seven_copy()
        previous_database = self.database.read_bytes()
        legacy = self.run_script("list", "session", script="cli")
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertIn("resume pending", legacy.stdout)
        legacy_history = self.run_script("history", run_id, script="cli")
        self.assertEqual(legacy_history.returncode, 0, legacy_history.stderr)
        self.assertIn("Saved Codex result: exit code 0", legacy_history.stdout)
        self.assertEqual(self.database.read_bytes(), previous_database)

        with lock_path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            blocked = self.run_script("resume", run_id, script="cli")
            self.assertEqual(blocked.returncode, 1, blocked.stderr)
            self.assertIn("Interactive workflow run is active.", blocked.stderr)
        legacy_blocker = self.database_rows(
            "SELECT result FROM run_diagnostic WHERE stage = 'resume_blocked' ORDER BY id DESC LIMIT 1"
        )
        self.assertEqual(legacy_blocker, [("Interactive workflow run is active.",)])

        resumed = self.run_script("resume", run_id, script="cli")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("Workflow complete.", resumed.stderr)
        migrated_history = self.run_script("history", run_id, script="cli")
        self.assertEqual(migrated_history.returncode, 0, migrated_history.stderr)
        self.assertIn("Continuation stopped: Interactive workflow run is active.", migrated_history.stdout)

    def test_diagnostic_write_failure_preserves_interactive_pause(self):
        setup = self.run_script(script="setup")
        self.assertEqual(setup.returncode, 0, setup.stderr)
        with closing(sqlite3.connect(self.database, autocommit=True)) as database:
            database.execute("""
                CREATE TRIGGER reject_diagnostics BEFORE INSERT ON worklog
                WHEN NEW.record_kind = 'handoff_diagnostic'
                BEGIN
                    SELECT RAISE(FAIL, 'test rejection');
                END
            """)
        self.install_codex("pass\n")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
        pid, master = self.start_in_terminal("--set", "work-name=review")
        self.wait_for_terminal_text(
            master, "Choose [r]etry, [s] resume without selected items, or [p]ause:"
        )
        os.write(master, b"p\n")
        exit_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(exit_code, 130, terminal)
        self.assertIn("Codex exited before writing the required output.", terminal)
        self.assertEqual(self.database_rows("SELECT status FROM workflow_run"), [("interrupted",)])
        self.assertEqual(
            self.database_rows("SELECT id FROM worklog WHERE record_kind = 'handoff_diagnostic'"), []
        )

    def test_codex_receives_prompt_and_repository_paths(self):
        arguments = self.root / "codex-arguments.json"
        self.install_codex(f"""\
import json
import os
import sys
from pathlib import Path
if Path.cwd().resolve() != Path(os.environ['CODEX_EXPECTED_ROOT']).resolve():
    raise SystemExit('Codex did not start in the repository checkout')
Path(os.environ['CODEX_ARGUMENTS']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')
output = Path.cwd() / '.plans/review/problem_definition.md'
output.parent.mkdir(parents=True, exist_ok=True)
output.write_text('Defined problem', encoding='utf-8')
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal(
            "--set", "work-name=review", environment={
                "CODEX_ARGUMENTS": str(arguments), "CODEX_EXPECTED_ROOT": str(self.root),
            }
        )
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
        command = json.loads(arguments.read_text(encoding="utf-8"))
        self.assertIn(len(command), (1, 2))
        if len(command) == 2:
            self.assertEqual(command[0], "--")
        received = command[-1]
        self.assertIn("Write the requested problem definition.", received)
        self.assertIn("problem_definition.md.template", received)
        self.assertIn("problem_definition.md", received)

    def test_literal_directory_without_inputs_and_template_completes_in_a_terminal(self):
        self.install_codex("""\
from pathlib import Path
path = Path('.plans/review/problem_definition.md')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text('Defined problem', encoding='utf-8')
""")
        self.write_workflow("""\
settings:
  dir: ./.plans/review
articulate_problem:
  type: interactive
  harness: codex
  initial_prompt: Write the requested problem definition.
  output:
    - file: {name: problem_definition.md}
steps: [$articulate_problem]
""")

        pid, master = self.start_in_terminal()
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(1,)])

    def test_bad_codex_exit_stops_and_records_reason_and_duration(self):
        for body, expected_code, status, reason in (
            ("raise SystemExit(3)\n", 1, "failed", "codex_exit_nonzero"),
            ("raise SystemExit(130)\n", 130, "interrupted", "interrupted"),
        ):
            with self.subTest(body=body):
                self.install_codex(body)
                (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
                self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
                pid, master = self.start_in_terminal("--set", "work-name=review")
                return_code, terminal = self.wait_for_terminal_process(pid, master)

                self.assertEqual(return_code, expected_code, terminal)
                outcome, duration, error = self.database_rows(
                    "SELECT status, duration_ns, error_category FROM worklog "
                    "WHERE step_index = 2 AND status != 'running' ORDER BY id DESC LIMIT 1"
                )[0]
                self.assertEqual((outcome, error), (status, reason))
                self.assertGreaterEqual(duration, 0)
                if status == "interrupted":
                    self.assertIn("Paused.", terminal)

    def test_clean_codex_exit_with_missing_or_empty_output_pauses_at_the_decision(self):
        for body, item in (
            ("pass\n", "problem_definition.md"),
            (
                "from pathlib import Path\nPath('.plans/review/problem_definition.md').touch()\n",
                "problem_definition.md",
            ),
        ):
            with self.subTest(body=body):
                self.install_codex(body)
                (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
                self.write_workflow(
                    WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n"
                )
                pid, master = self.start_in_terminal("--set", "work-name=review")
                prompt = self.wait_for_terminal_text(
                    master, "Choose [r]etry, [s] resume without selected items, or [p]ause:"
                )
                self.assertIn(item, prompt)
                os.write(master, b"p\n")
                return_code, terminal = self.wait_for_terminal_process(pid, master)

                self.assertEqual(return_code, 130, terminal)
                [(run_id,)] = self.database_rows(
                    "SELECT run_id FROM workflow_run ORDER BY started_at DESC LIMIT 1"
                )
                self.assertEqual(
                    self.database_rows(
                        "SELECT phase FROM workflow_interactive_handoff WHERE run_id = ?", (run_id,)
                    ),
                    [("exited",)],
                )
                self.assertEqual(
                    self.database_rows(
                        "SELECT status FROM worklog WHERE run_id = ? AND step_index = 2 "
                        "AND record_kind = 'step_status' AND status != 'running'", (run_id,)
                    ),
                    [],
                )

    def test_ctrl_c_exit_without_document_pauses_and_the_same_run_can_continue(self):
        self.install_codex(r"""
import os
import termios
import tty
from pathlib import Path

previous_mode = termios.tcgetattr(0)
try:
    tty.setraw(0, termios.TCSANOW)
    Path('codex-ready-for-key').touch()
    assert os.read(0, 1) == b'\x03'
    raise SystemExit(130)
finally:
    termios.tcsetattr(0, termios.TCSANOW, previous_mode)
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
        pid, master = self.start_in_terminal("--set", "work-name=review")
        self.wait_for_path(self.root / "codex-ready-for-key", pid)
        os.write(master, b"\x03")
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        [(run_id, status)] = self.database_rows("SELECT run_id, status FROM workflow_run")
        self.assertEqual((return_code, status), (130, "interrupted"), terminal)
        self.assertIn(f"harness resume {run_id}", terminal)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(1,)])

        listed = self.run_script("list", "session", script="cli")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(run_id, listed.stdout)

        self.install_codex("""\
from pathlib import Path
Path('.plans/review/problem_definition.md').write_text('Defined problem', encoding='utf-8')
""")
        pid, master = self.start_in_terminal(run_id, script="resume_workflow")
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(2,)])

    def test_missing_codex_records_the_fixed_launch_error(self):
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.install_codex("pass\n")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal()
        self.wait_for_terminal_text(master, "work-name (mandatory)")
        (self.root / "bin" / "codex").unlink()
        os.write(master, b"review\n\n")
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 1, terminal)
        self.assertEqual(
            self.database_rows(
                "SELECT error_category FROM worklog WHERE step_index = 2 AND status = 'failed'"
            ),
            [("codex_start_failed",)],
        )

    def test_symlinked_output_that_escapes_run_directory_fails(self):
        escaped = self.root / "escaped.md"
        self.install_codex("from pathlib import Path\nPath('.plans/review/problem_definition.md').write_text('bad')\n")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        run_directory = self.root / ".plans" / "review"
        run_directory.mkdir(parents=True)
        (run_directory / "problem_definition.md").symlink_to(escaped)
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal("--set", "work-name=review")
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 1, terminal)
        self.assertFalse(escaped.exists())
        self.assertIn("output", terminal.lower())


class InteractiveRecoveryTests(InteractiveWorkflowTestCase):
    def _start_waiting_codex(self, *, shared_agent=False):
        started = self.root / "codex-started"
        child_pid = self.root / "codex.pid"
        release = self.root / "codex-release"
        finished = self.root / "codex-finished"
        self.install_codex(f"""\
import os
import time
import signal
from pathlib import Path
signal.signal(signal.SIGHUP, signal.SIG_IGN)
path = Path('.plans/review/problem_definition.md')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text('Defined problem', encoding='utf-8')
Path({str(child_pid)!r}).write_text(str(os.getpid()), encoding='utf-8')
Path({str(started)!r}).touch()
while not Path({str(release)!r}).exists():
    time.sleep(0.01)
Path({str(finished)!r}).touch()
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        settings = SHARED_WORK_SETTINGS if shared_agent else WORK_SETTINGS
        interactive = SHARED_INTERACTIVE if shared_agent else INTERACTIVE
        self.write_workflow(settings + interactive + "steps: [$work_settings, $articulate_problem]\n")
        launcher_pid, master = self.start_in_terminal("--set", "work-name=review")
        self.wait_for_path(started, launcher_pid)
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        return run_id, launcher_pid, master, int(child_pid.read_text(encoding="utf-8")), release, finished

    def _record_exit(self, run_id, *, stale=False):
        result = subprocess.run(
            [sys.executable, "-c", """\
from database import InteractiveHandoffState, load_interactive_handoff, record_interactive_exit
import sys
handoff = load_interactive_handoff(sys.argv[1])
if sys.argv[2] == 'stale':
    handoff = InteractiveHandoffState(
        handoff.execution, 'stale-launch-id', 'launched', None, None, None, None,
    )
print(record_interactive_exit(handoff, exit_code=0, launch_error=None,
                              changed_at='2026-01-01T00:00:00Z', duration_ns=7))
""", run_id, "stale" if stale else "current"],
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(self.root / "scripts")},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def _kill_launcher_and_codex(self, launcher_pid, master, codex_pid):
        self._kill_launcher(launcher_pid)
        try:
            os.kill(codex_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.close(master)
        self._reap_launcher(launcher_pid)

    def _kill_launcher(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        # The PTY leader can remain unreapable while its terminal still has a
        # foreground child.  The caller retains the master and cleanup signal.
        time.sleep(0.05)

    def _reap_launcher(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
            time.sleep(0.02)
        self.fail("launcher did not stop after the terminal closed")

    def test_saved_exit_event_is_adopted_once_and_duplicate_recording_is_rejected(self):
        run_id, launcher_pid, master, codex_pid, _, _ = self._start_waiting_codex()

        self.assertEqual(self._record_exit(run_id, stale=True), "False")
        self.assertEqual(
            self.database_rows("SELECT phase FROM workflow_interactive_handoff"), [("launched",)]
        )
        self.assertEqual(self._record_exit(run_id), "True")
        self.assertEqual(self._record_exit(run_id), "False")
        self._kill_launcher_and_codex(launcher_pid, master, codex_pid)
        (self.root / "bin" / "codex").unlink()
        resumed = self.run_script(run_id, script="resume_workflow", environment={"PATH": str(self.root / "bin")})

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(
            self.database_rows(
                "SELECT attempt, status, origin_id IS NOT NULL FROM worklog "
                "WHERE step_index = 2 AND status != 'running'"
            ),
            [(1, "succeeded", 1)],
        )
        self.assertEqual(self.database_rows("SELECT * FROM workflow_interactive_handoff"), [])

    def test_changed_yaml_leaves_a_committed_exit_event_for_recovery(self):
        run_id, launcher_pid, master, codex_pid, _, _ = self._start_waiting_codex(shared_agent=True)
        self.assertEqual(self._record_exit(run_id), "True")
        event = self.database_rows("SELECT exit_event_id FROM workflow_interactive_handoff")[0][0]
        self._kill_launcher_and_codex(launcher_pid, master, codex_pid)
        self.write_workflow(
            (self.root / "workflow.yml").read_text(encoding="utf-8").replace(
                "reasoning-level: high", "reasoning-level: low",
            )
        )

        resumed = self.run_script(run_id, script="resume_workflow")

        self.assertEqual(resumed.returncode, 1)
        self.assertIn("Workflow YAML changed", resumed.stderr)
        self.assertEqual(
            self.database_rows("SELECT phase, exit_event_id FROM workflow_interactive_handoff"),
            [("exited", event)],
        )
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(1,)])

    def test_killed_launcher_leaves_its_codex_child_active_and_retry_recovers_the_draft(self):
        run_id, launcher_pid, master, codex_pid, release, finished = self._start_waiting_codex()
        self.addCleanup(self._reap_launcher, launcher_pid)
        self.addCleanup(lambda: os.close(master) if master >= 0 else None)
        self.addCleanup(release.touch)
        self._kill_launcher(launcher_pid)

        blocked = self.run_script(run_id, script="resume_workflow")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("active", blocked.stderr.lower())

        release.touch()
        deadline = time.monotonic() + 5
        while not finished.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(finished.exists(), "Codex fixture did not finish after release")
        os.close(master)
        master = -1

        return_code, terminal = 1, ""
        for _ in range(5):
            resumed_pid, resumed_master = self.start_in_terminal(run_id, script="resume_workflow")
            return_code, terminal = self.wait_for_terminal_process(resumed_pid, resumed_master)
            if return_code != 1 or "active" not in terminal.lower():
                break
            time.sleep(0.05)
        self.assertEqual(return_code, 0, terminal)
        self.assertTrue((self.root / ".plans/review/problem_definition.md").is_file())
        self.assertEqual(
            self.database_rows(
                "SELECT attempt, status FROM worklog WHERE step_index = 2 AND status != 'running'"
            ),
            [(1, "interrupted"), (2, "succeeded")],
        )

    def test_resume_launches_the_ready_handoff_and_rejects_a_stale_launch_id(self):
        self.install_codex("""\
from pathlib import Path
Path('.plans/review/problem_definition.md').write_text('Defined problem', encoding='utf-8')
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
        launcher = self.root / "scripts" / "interactive_launcher.py"
        original_launcher = launcher.read_bytes()
        launcher.write_text("raise SystemExit(75)\n", encoding="utf-8")
        pid, master = self.start_in_terminal("--set", "work-name=review")
        code, terminal = self.wait_for_terminal_process(pid, master)
        self.assertEqual(code, 75, terminal)
        [(run_id,)] = self.database_rows("SELECT run_id FROM workflow_interactive_handoff WHERE phase = 'ready'")
        launcher.write_bytes(original_launcher)

        pid, master = self.start_in_terminal(run_id, "stale", script="interactive_launcher")
        code, terminal = self.wait_for_terminal_process(pid, master)
        self.assertEqual(code, 1, terminal)
        self.assertIn("no longer ready", terminal)
        self.assertEqual(self.database_rows("SELECT phase FROM workflow_interactive_handoff"), [("ready",)])
        self.assertFalse((self.root / ".plans/review/problem_definition.md").exists())

        pid, master = self.start_in_terminal(run_id, script="resume_workflow")
        code, terminal = self.wait_for_terminal_process(pid, master)
        self.assertEqual(code, 0, terminal)
        self.assertEqual(
            self.database_rows(
                "SELECT attempt, status FROM worklog "
                "WHERE step_index = 2 AND record_kind = 'step_status' ORDER BY id"
            ),
            [(1, "running"), (1, "succeeded")],
        )

    def test_no_terminal_resume_interruption_can_continue_from_a_terminal(self):
        self.install_codex("""\
from pathlib import Path
path = Path('.plans/review/problem_definition.md')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text('Defined problem', encoding='utf-8')
""")
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
        interrupted = self.run_script("--set", "work-name=review")
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]

        self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
        self.assertIn("terminal_required", interrupted.stderr)
        retry_without_terminal = self.run_script(run_id, script="resume_workflow")
        self.assertEqual(retry_without_terminal.returncode, 130, retry_without_terminal.stderr)

        resumed_pid, resumed_master = self.start_in_terminal(run_id, script="resume_workflow")
        return_code, terminal = self.wait_for_terminal_process(resumed_pid, resumed_master)
        self.assertEqual(return_code, 0, terminal)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(2,)])

    def test_resume_restores_settings_from_multiple_builtin_input_steps(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  title: {type: mandatory}
  dir: ./.plans/{work-name}
first: {type: command_line_input, input: [work-name]}
second: {type: command_line_input, input: [title]}
broken: {type: plain, script_path: scripts/observing.py, label: broken, failure: stop}
steps: [$first, $second, $broken]
""")
        failed = self.run_script(answers="review\nRoadmap\n")
        run_id = self.database_rows("SELECT run_id FROM workflow_run")[0][0]
        (self.root / "scripts" / "observing.py").write_text(
            """\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        if context.settings != {'work-name': 'review', 'title': 'Roadmap', 'dir': './.plans/review'}:
            raise RuntimeError('settings were not restored')
        return context
""", encoding="utf-8"
        )

        self.assertEqual(failed.returncode, 1, failed.stderr)
        resumed = self.run_script(run_id, script="resume_workflow")

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertNotIn("work-name", resumed.stdout)
        self.assertNotIn("title", resumed.stdout)
        self.assertIn("[3/3] broken started", resumed.stderr)
