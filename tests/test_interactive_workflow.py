import json
import os
import pty
import select
import signal
import subprocess
import sys
import time

from test_workflow import WorkflowTestCase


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


class InteractiveWorkflowTestCase(WorkflowTestCase):
    def install_codex(self, body):
        executable = self.root / "bin" / "codex"
        executable.parent.mkdir(exist_ok=True)
        executable.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        executable.chmod(0o755)
        return executable

    def start_in_terminal(self, *arguments, script="main", environment=None):
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.root)
            child_environment = os.environ.copy()
            child_environment["PATH"] = str(self.root / "bin")
            child_environment.update(environment or {})
            os.execvpe(
                sys.executable,
                [sys.executable, str(self.root / "scripts" / f"{script}.py"), *arguments],
                child_environment,
            )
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


class WorkflowValidationTests(InteractiveWorkflowTestCase):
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
    def test_terminal_handoff_runs_codex_then_applies_its_exit_event_once(self):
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
        (self.root / "problem_definition.md.template").write_text("Guide", encoding="utf-8")
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal(
            "--set", "work-name=review",
            environment={"CODEX_STARTED": str(started), "CODEX_RELEASE": str(release)},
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
        history = self.run_script(run_id, script="run_history")
        self.assertEqual(history.returncode, 0, history.stderr)
        self.assertIn("Interactive handoff: launched", history.stdout)

        release.touch()
        return_code, terminal = self.wait_for_terminal_process(pid, master)

        self.assertEqual(return_code, 0, terminal)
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

    def test_bad_codex_exit_or_output_stops_and_records_reason_and_duration(self):
        for body, expected_code, status, reason in (
            ("raise SystemExit(3)\n", 1, "failed", "codex_exit_nonzero"),
            ("raise SystemExit(130)\n", 130, "interrupted", "interrupted"),
            ("pass\n", 130, "interrupted", "interactive_output_missing"),
            (
                "from pathlib import Path\nPath('.plans/review/problem_definition.md').touch()\n",
                130, "interrupted", "interactive_output_empty",
            ),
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
        self.assertIn(f"./harness resume {run_id}", terminal)
        self.assertEqual(self.database_rows("SELECT completed_steps FROM workflow_run_state"), [(1,)])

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
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")

        pid, master = self.start_in_terminal("--set", "work-name=review")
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
    def _start_waiting_codex(self):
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
        self.write_workflow(WORK_SETTINGS + INTERACTIVE + "steps: [$work_settings, $articulate_problem]\n")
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
        resumed = self.run_script(run_id, script="resume_workflow")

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
        run_id, launcher_pid, master, codex_pid, _, _ = self._start_waiting_codex()
        self.assertEqual(self._record_exit(run_id), "True")
        event = self.database_rows("SELECT exit_event_id FROM workflow_interactive_handoff")[0][0]
        self._kill_launcher_and_codex(launcher_pid, master, codex_pid)
        self.write_workflow((self.root / "workflow.yml").read_text(encoding="utf-8") + "# changed\n")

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
            self.database_rows("SELECT attempt, status FROM worklog WHERE step_index = 2 ORDER BY id"),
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
