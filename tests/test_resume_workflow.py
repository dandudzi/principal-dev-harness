import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from test_workflow import PROJECT, WORK_SETTINGS, WorkflowTestCase


FILE_WRITER_STEP = """\
from pathlib import Path
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        path = Path(context.settings['dir']) / config['path']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config['contents'], encoding='utf-8')
        return context
"""

FILE_READER_STEP = """\
from pathlib import Path
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        path = Path(context.settings['dir']) / config['path']
        contents = path.read_text(encoding='utf-8')
        with Path('context-read.txt').open('a', encoding='utf-8') as output:
            output.write(contents)
        return context
"""

FAILING_STEP = """\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        raise RuntimeError('stop')
"""

PASSING_STEP = """\
from pathlib import Path
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        Path('fixed-ran').write_text('yes', encoding='utf-8')
        return context
"""

INTERRUPTING_STEP = """\
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    saves_run_settings = True

    def validate(self, context, config):
        pass

    def run(self, context, config):
        raise KeyboardInterrupt
"""

CREDENTIAL_SESSION_FAIL_STEP = """\
import os
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        if not os.environ['AGENT_TOKEN']:
            raise RuntimeError('missing token')
        context.agent_session.save('fake', 'session-1')
        raise KeyboardInterrupt
"""

CREDENTIAL_SESSION_RETRY_STEP = """\
import os
from pathlib import Path
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        session = context.agent_session.load()
        if session is None or session.session_id != 'session-1':
            raise RuntimeError('missing session')
        Path('current-token').write_text(os.environ['AGENT_TOKEN'], encoding='utf-8')
        return context
"""

INVALID_SETTINGS_STEP = """\
from dataclasses import replace
from workflow_step import WorkflowStep


class Step(WorkflowStep):
    def validate(self, context, config):
        pass

    def run(self, context, config):
        return replace(context, settings={'bad': 1})
"""

FAILING_STEP += '#' * (len(PASSING_STEP) - len(FAILING_STEP))


class WorkflowResumeTests(WorkflowTestCase):
    def setUp(self):
        super().setUp()
        (self.root / 'scripts' / 'file_writer.py').write_text(FILE_WRITER_STEP, encoding='utf-8')
        (self.root / 'scripts' / 'file_reader.py').write_text(FILE_READER_STEP, encoding='utf-8')
        (self.root / 'scripts' / 'failing.py').write_text(FAILING_STEP, encoding='utf-8')
        self.install_launcher()

    def install_launcher(self):
        shutil.copy2(Path(__file__).resolve().parents[1] / 'harness', self.root / 'harness')
        python = self.root / '.venv' / 'bin' / 'python'
        python.parent.mkdir(parents=True)
        python.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding='utf-8'
        )
        python.chmod(0o755)

    def run_resume(self, run_id, *, answers='', cwd=None):
        return subprocess.run(
            [str(self.root / 'harness'), 'resume', run_id], cwd=cwd or self.root, input=answers,
            capture_output=True, text=True, timeout=5,
        )

    def start_failing_run(self, workflow, *, answers='', arguments=()):
        result = self.run_workflow(workflow, *arguments, answers=answers)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(self.database.exists(), result.stderr)
        run_id = self.database_rows('SELECT run_id FROM workflow_run ORDER BY rowid DESC')[0][0]
        return run_id

    def test_resume_keeps_the_original_run_id_and_runs_only_unfinished_positions(self):
        workflow = WORK_SETTINGS + """\
first: {type: plain, script_path: scripts/probe.py, label: first}
broken: {type: plain, script_path: scripts/failing.py}
last: {type: plain, script_path: scripts/probe.py, label: last}
steps: [$work_settings, $first, $broken, $last]
"""
        run_id = self.start_failing_run(workflow, arguments=('--set', 'work-name=review'))
        (self.root / 'scripts' / 'failing.py').write_text(PASSING_STEP, encoding='utf-8')

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn(f'Run resumed. Run ID {run_id}', resumed.stderr)
        self.assertIn('[3/4] broken started', resumed.stderr)
        self.assertIn('[4/4] last started', resumed.stderr)
        records = [json.loads(line)[0] for line in (self.root / 'steps.jsonl').read_text().splitlines()]
        self.assertEqual(records, ['first', 'last'])
        self.assertEqual(
            self.database_rows('SELECT completed_steps FROM workflow_run_state WHERE run_id = ?', (run_id,)),
            [(4,)],
        )

    def test_interrupted_work_settings_reuse_original_cli_values_without_prompting(self):
        settings_script = self.root / 'scripts' / 'work_settings.py'
        settings_script.write_text(INTERRUPTING_STEP, encoding='utf-8')
        workflow = WORK_SETTINGS + 'steps: [$work_settings]\n'
        result = self.run_workflow(workflow, '--set', 'work-name=review')
        self.assertEqual(result.returncode, 130, result.stderr)
        run_id = result.stdout.strip()
        shutil.copy2(PROJECT / 'scripts' / 'work_settings.py', settings_script)

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertNotIn('work-name', resumed.stderr)
        self.assertEqual(self.rows()[run_id], {'work-name': 'review', 'dir': './.plans/review'})

    def test_unfinished_interactive_work_settings_prompt_again_on_resume(self):
        settings_script = self.root / 'scripts' / 'work_settings.py'
        settings_script.write_text(INTERRUPTING_STEP, encoding='utf-8')
        workflow = WORK_SETTINGS + 'steps: [$work_settings]\n'
        result = self.run_workflow(workflow)
        self.assertEqual(result.returncode, 130, result.stderr)
        run_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
        shutil.copy2(PROJECT / 'scripts' / 'work_settings.py', settings_script)

        resumed = self.run_resume(run_id, answers='review\n\n')

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn('work-name', resumed.stdout)
        self.assertEqual(self.rows()[run_id], {'work-name': 'review', 'dir': './.plans/review'})

    def test_resume_uses_fixed_python_source_even_when_its_size_and_mtime_match(self):
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
steps: [$broken]
"""
        run_id = self.start_failing_run(workflow)
        script = self.root / 'scripts' / 'failing.py'
        original = script.stat()
        replacement = PASSING_STEP
        self.assertEqual(len(replacement), original.st_size)
        script.write_text(replacement, encoding='utf-8')
        os.utime(script, ns=(original.st_atime_ns, original.st_mtime_ns))

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue((self.root / 'fixed-ran').is_file())
        self.assertEqual(
            self.database_rows("SELECT attempt, status FROM worklog WHERE origin_id IS NULL ORDER BY id"),
            [(1, 'running'), (1, 'failed'), (2, 'running'), (2, 'succeeded')],
        )

    def test_interrupted_agent_step_reloads_session_and_current_credentials_on_retry(self):
        script = self.root / 'scripts' / 'failing.py'
        script.write_text(CREDENTIAL_SESSION_FAIL_STEP, encoding='utf-8')
        previous_token = os.environ.get('AGENT_TOKEN')
        try:
            os.environ['AGENT_TOKEN'] = 'old-credential'
            result = self.run_workflow(
                'settings: {}\nagent: {type: plain, script_path: scripts/failing.py}\nsteps: [$agent]\n'
            )
            self.assertEqual(result.returncode, 130, result.stderr)
            run_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
            script.write_text(CREDENTIAL_SESSION_RETRY_STEP, encoding='utf-8')
            os.environ['AGENT_TOKEN'] = 'new-credential'

            resumed = self.run_resume(run_id)
        finally:
            if previous_token is None:
                os.environ.pop('AGENT_TOKEN', None)
            else:
                os.environ['AGENT_TOKEN'] = previous_token

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual((self.root / 'current-token').read_text(encoding='utf-8'), 'new-credential')
        database_bytes = self.database.read_bytes()
        self.assertNotIn(b'old-credential', database_bytes)
        self.assertNotIn(b'new-credential', database_bytes)

    def test_retry_failure_stops_before_later_steps(self):
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
later: {type: plain, script_path: scripts/probe.py, label: later}
steps: [$broken, $later]
"""
        run_id = self.start_failing_run(workflow)

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 1)
        self.assertIn('[1/2] broken failed', resumed.stderr)
        self.assertFalse((self.root / 'steps.jsonl').exists())
        self.assertEqual(
            self.database_rows(
                "SELECT attempt, status FROM worklog WHERE origin_id IS NULL ORDER BY id"
            ),
            [(1, 'running'), (1, 'failed'), (2, 'running'), (2, 'failed')],
        )

    def test_invalid_returned_settings_fail_without_advancing_saved_position(self):
        script = self.root / 'scripts' / 'failing.py'
        script.write_text(INVALID_SETTINGS_STEP, encoding='utf-8')
        result = self.run_workflow(
            'settings: {}\ninvalid: {type: plain, script_path: scripts/failing.py}\nsteps: [$invalid]\n'
        )

        self.assertEqual(result.returncode, 1)
        run_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
        self.assertEqual(
            self.database_rows('SELECT completed_steps FROM workflow_run_state WHERE run_id = ?', (run_id,)),
            [(0,)],
        )

    def test_resume_reads_successful_context_file_without_storing_its_contents_in_sqlite(self):
        workflow = WORK_SETTINGS + """\
write:
  type: plain
  script_path: scripts/file_writer.py
  path: context/result.txt
  contents: very-private-context
broken: {type: plain, script_path: scripts/failing.py}
read: {type: plain, script_path: scripts/file_reader.py, path: context/result.txt}
steps: [$work_settings, $write, $broken, $read]
"""
        run_id = self.start_failing_run(workflow, arguments=('--set', 'work-name=review'))
        (self.root / 'scripts' / 'failing.py').write_text(PASSING_STEP, encoding='utf-8')

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual((self.root / 'context-read.txt').read_text(encoding='utf-8'), 'very-private-context')
        with closing(sqlite3.connect(self.database)) as database:
            dump = '\n'.join(str(row) for row in database.execute('SELECT * FROM worklog'))
        self.assertNotIn('very-private-context', dump)
        self.assertTrue((self.root / '.plans' / 'review' / 'context' / 'result.txt').is_file())

    def test_resume_reports_a_missing_required_context_file_by_its_relative_path(self):
        workflow = WORK_SETTINGS + """\
broken: {type: plain, script_path: scripts/failing.py}
read: {type: plain, script_path: scripts/file_reader.py, path: context/missing.txt}
steps: [$work_settings, $broken, $read]
"""
        run_id = self.start_failing_run(workflow, arguments=('--set', 'work-name=review'))
        (self.root / 'scripts' / 'failing.py').write_text(PASSING_STEP, encoding='utf-8')

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 1)
        self.assertIn('context_file_missing', resumed.stderr)
        self.assertIn('context/missing.txt', resumed.stderr)
        self.assertNotIn(str(self.root), resumed.stderr)

    def test_resume_rejects_changed_yaml_before_writing_new_history(self):
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
steps: [$broken]
"""
        run_id = self.start_failing_run(workflow)
        before = self.database.read_bytes()
        self.write_workflow(workflow.replace('scripts/failing.py', 'scripts/probe.py'))

        resumed = self.run_resume(run_id)

        self.assertEqual(resumed.returncode, 1)
        self.assertIn('Workflow YAML changed', resumed.stderr)
        self.assertEqual(self.database.read_bytes(), before)

    def test_resume_rejects_missing_yaml_or_invalid_scripts_before_writing_history(self):
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
steps: [$broken]
"""
        for kind in ('missing_yaml', 'invalid_script'):
            with self.subTest(kind=kind):
                run_id = self.start_failing_run(workflow)
                if kind == 'missing_yaml':
                    (self.root / 'workflow.yml').unlink()
                else:
                    (self.root / 'scripts' / 'failing.py').unlink()
                before = self.database.read_bytes()

                resumed = self.run_resume(run_id)

                self.assertEqual(resumed.returncode, 1)
                self.assertEqual(self.database.read_bytes(), before)
                self.assertIn('workflow', resumed.stderr.lower())
                (self.root / 'scripts' / 'failing.py').write_text(FAILING_STEP, encoding='utf-8')

    def test_resume_uses_original_working_directory_for_relative_files(self):
        working_directory = self.root / 'nested'
        steps = working_directory / 'scripts'
        steps.mkdir(parents=True)
        for script in ('failing.py', 'probe.py'):
            shutil.copy2(self.root / 'scripts' / script, steps / script)
        self.database = working_directory / '.harness' / 'db.sqlite3'
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
later: {type: plain, script_path: scripts/probe.py, label: later}
steps: [$broken, $later]
"""
        self.write_workflow(workflow, 'nested/workflow.yml')
        initial = self.run_script(cwd=working_directory)
        self.assertEqual(initial.returncode, 1, initial.stderr)
        run_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
        (steps / 'failing.py').write_text(PASSING_STEP, encoding='utf-8')

        resumed = self.run_resume(run_id, cwd=working_directory)

        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue((working_directory / 'steps.jsonl').is_file())
        self.assertFalse((self.root / 'steps.jsonl').exists())

    def test_resume_refuses_missing_original_directory_or_different_checkout(self):
        workflow = """\
settings: {}
broken: {type: plain, script_path: scripts/failing.py}
steps: [$broken]
"""
        for column, value, expected in (
            ('working_directory', str(self.root / 'missing'), 'original working directory'),
            ('checkout_path', str(self.root / 'other-checkout'), 'different checkout'),
        ):
            with self.subTest(column=column):
                run_id = self.start_failing_run(workflow)
                with closing(sqlite3.connect(self.database)) as database:
                    database.execute(
                        f'UPDATE workflow_run_state SET {column} = ? WHERE run_id = ?',
                        (value, run_id),
                    )
                    database.commit()
                before = self.database.read_bytes()

                resumed = self.run_resume(run_id)

                self.assertEqual(resumed.returncode, 1)
                self.assertIn(expected, resumed.stderr)
                self.assertEqual(self.database.read_bytes(), before)

    def test_resume_returns_immediately_for_an_active_run(self):
        started = self.root / 'started'
        proceed = self.root / 'proceed'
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
            [sys.executable, 'scripts/main.py'], cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.wait_for_file(started, process)
            run_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
            resumed = self.run_resume(run_id)
            self.assertEqual(resumed.returncode, 1)
            self.assertIn('Workflow run is active.', resumed.stderr)
            self.assertIsNone(process.poll())
            self.write_workflow('settings: {}\nsteps: []\n', 'other.yml')
            other = self.run_script('other.yml')
            self.assertEqual(other.returncode, 0, other.stderr)
        finally:
            proceed.touch()
            _, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)

    def test_resume_reports_unknown_completed_or_insufficient_runs_without_writing(self):
        completed = self.run_workflow('settings: {}\nsteps: []\n')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        completed_id = self.database_rows('SELECT run_id FROM workflow_run')[0][0]
        complete = self.run_resume(completed_id)
        unknown = self.run_resume('does-not-exist')
        with closing(sqlite3.connect(self.database)) as database:
            database.execute(
                """
                INSERT INTO workflow_run
                (run_id, config_path, config_hash, step_count, started_at, finished_at, status)
                VALUES ('legacy', 'workflow.yml', 'hash', 1, '2026-01-01T00:00:00Z',
                        '2026-01-01T00:01:00Z', 'failed')
                """
            )
            database.commit()
        before = self.database.read_bytes()
        insufficient = self.run_resume('legacy')

        self.assertEqual(complete.returncode, 1)
        self.assertIn('Workflow run is already complete.', complete.stderr)
        self.assertEqual(unknown.returncode, 1)
        self.assertIn('Unknown run ID: does-not-exist', unknown.stderr)
        self.assertEqual(insufficient.returncode, 1)
        self.assertIn('resume state', insufficient.stderr.lower())
        self.assertEqual(self.database.read_bytes(), before)


class WorkSettingsAtomicityTests(WorkflowTestCase):
    def test_failed_outcome_write_leaves_settings_and_completed_position_unchanged(self):
        initial = self.run_workflow('settings: {}\nsteps: []\n')
        self.assertEqual(initial.returncode, 0, initial.stderr)
        with closing(sqlite3.connect(self.database)) as database:
            database.execute(
                """CREATE TRIGGER reject_work_settings_outcome BEFORE INSERT ON worklog
                WHEN NEW.origin_id IS NULL AND NEW.status = 'succeeded'
                BEGIN SELECT RAISE(FAIL, 'outcome blocked'); END"""
            )
        self.write_workflow(WORK_SETTINGS + 'steps: [$work_settings]\n')

        result = self.run_script('--set', 'work-name=review')

        self.assertEqual(result.returncode, 1)
        run_id = result.stdout.strip()
        self.assertEqual(
            self.database_rows('SELECT settings FROM run_settings WHERE run_id = ?', (run_id,)), []
        )
        self.assertEqual(
            self.database_rows(
                'SELECT completed_steps FROM workflow_run_state WHERE run_id = ?', (run_id,)
            ),
            [(0,)],
        )
