import sqlite3
import subprocess
import sys
import tomllib
import unittest
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil


PROJECT = Path(__file__).resolve().parents[1]
CLI = PROJECT / "scripts" / "cli.py"
VERSION = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


FAKE_PYTHON = """#!/bin/sh
set -eu
if [ "$1" = "-I" ]; then
    exec "$TEST_PYTHON" "$@"
fi
if [ "$1" = "-c" ]; then
    case "$2" in
        *version_info*) printf '%s\\n' "${FAKE_PYTHON_VERSION:-3.15}" ;;
        *) printf '%s\\n' "__VERSION__" ;;
    esac
    exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
    environment=$3
    mkdir -p "$environment/bin"
    cp "$0" "$environment/bin/python"
    cat > "$environment/bin/harness" <<'HARNESS'
#!/bin/sh
set -eu
case "${1-}" in
    --version) printf '%s\\n' '__VERSION__' ;;
    init) : > workflow.yml ;;
    *) exit 0 ;;
esac
HARNESS
    chmod +x "$environment/bin/harness"
    exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
    [ "${FAIL_INSTALL-}" != "1" ]
    exit 0
fi
exit 1
"""


class HarnessCommandTests(unittest.TestCase):
    """Acceptance tests for the installed-command contract.

    The source command entry point is used with the active test interpreter.
    It is the same entry point that the installed `harness` command exposes,
    while each temporary directory represents an invoking project.
    """

    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.project = Path(self.directory) / "project"
        self.project.mkdir()

    def run_harness(self, *arguments, cwd=None, answer=""):
        return subprocess.run(
            [sys.executable, str(CLI), *arguments],
            cwd=cwd or self.project,
            input=answer,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def write_workflow(self, contents):
        (self.project / "workflow.yml").write_text(contents, encoding="utf-8")

    def test_version_reports_the_installed_version_outside_a_project(self):
        for prefix in ((), ("run",)):
            with self.subTest(prefix=prefix):
                result = self.run_harness(*prefix, "--version")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), VERSION)
                self.assertFalse((self.project / ".harness").exists())

    def test_help_shows_how_to_create_a_starter_workflow(self):
        result = self.run_harness("--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"(?m)^  init\s+Create a starter workflow\.yml\.$")
        self.assertRegex(result.stdout, r"(?m)^  run\s+Run workflow\.yml in the current directory\.$")
        self.assertEqual(list(self.project.iterdir()), [])

    def test_run_help_shows_usage_and_options_without_creating_state(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self.run_harness("run", flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage: harness run", result.stdout)
                self.assertIn("--set NAME=VALUE", result.stdout)
                self.assertEqual(list(self.project.iterdir()), [])

    def test_init_creates_the_starter_workflow_and_local_ignore_rules(self):
        result = self.run_harness("init")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("[y/N]", result.stdout)
        self.assertEqual({path.name for path in self.project.iterdir()}, {"workflow.yml", ".gitignore"})
        self.assertEqual(
            (self.project / ".gitignore").read_text(encoding="utf-8").splitlines(),
            ["/.plans/", "/.harness/", "/workflow.md"],
        )
        workflow = (self.project / "workflow.yml").read_text(encoding="utf-8")
        self.assertIn(
            "steps:\n"
            "  - $workflow_validation\n"
            "  - $work_settings\n"
            "  - $articulate_problem\n"
            "  - $problem_definition\n",
            workflow,
        )
        self.assertIn("name: articulated_problem.md", workflow)
        self.assertIn("template_resource: articulated_problem.md.template", workflow)

    def test_validation_accepts_the_previous_starter_template_name(self):
        workflow = (PROJECT / "examples" / "workflow.yml").read_text(encoding="utf-8")
        self.write_workflow(workflow.replace(
            "articulated_problem.md.template", "problem_definition.md.template",
        ))

        validated = subprocess.run(
            [sys.executable, str(PROJECT / "scripts" / "validate_workflow.py"), "workflow.yml"],
            cwd=self.project, capture_output=True, text=True, timeout=10,
        )

        self.assertEqual(validated.returncode, 0, validated.stderr)

    def test_init_keeps_an_existing_workflow_without_confirmation(self):
        existing = "settings: {}\nsteps: []\n# user owned\n"
        self.write_workflow(existing)

        for answer in ("", "\n", "no\n"):
            with self.subTest(answer=answer):
                result = self.run_harness("init", answer=answer)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Replace existing workflow.yml with the starter? [y/N]", result.stdout)
                self.assertIn("Kept existing workflow.yml.", result.stdout)
                self.assertEqual((self.project / "workflow.yml").read_text(encoding="utf-8"), existing)
        self.assertIn("/.harness/", (self.project / ".gitignore").read_text(encoding="utf-8"))
        self.assertFalse((self.project / ".harness").exists())

    def test_init_replaces_an_existing_workflow_after_confirmation(self):
        self.write_workflow("settings: {}\nsteps: []\n# user owned\n")

        result = self.run_harness("init", answer="yes\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Replace existing workflow.yml with the starter? [y/N]", result.stdout)
        self.assertIn("Replaced workflow.yml.", result.stdout)
        self.assertEqual(
            (self.project / "workflow.yml").read_bytes(),
            (PROJECT / "examples" / "workflow.yml").read_bytes(),
        )
        self.assertEqual({path.name for path in self.project.iterdir()}, {"workflow.yml", ".gitignore"})

    def test_init_preserves_gitignore_entries_and_adds_each_missing_rule_once(self):
        gitignore = self.project / ".gitignore"
        gitignore.write_bytes(b"# Local rules\r\n*.tmp\r\n.plans/")
        expected = b"# Local rules\r\n*.tmp\r\n.plans/\r\n/.harness/\r\n/workflow.md\r\n"

        for _ in range(2):
            result = self.run_harness("init")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(gitignore.read_bytes(), expected)

    def test_missing_workflow_fails_before_creating_project_state(self):
        for prefix in ((), ("run",)):
            with self.subTest(prefix=prefix):
                result = self.run_harness(*prefix)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("workflow.yml", result.stderr)
                self.assertFalse((self.project / ".harness").exists())

    def test_positional_workflow_filename_is_rejected(self):
        self.write_workflow("settings: {}\nsteps: []\n")

        for prefix in ((), ("run",)):
            with self.subTest(prefix=prefix):
                result = self.run_harness(*prefix, "other-workflow.yml")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("unrecognized arguments: other-workflow.yml", result.stderr)
                self.assertFalse((self.project / ".harness").exists())

    def test_both_run_forms_save_the_same_repeated_settings(self):
        self.write_workflow("""\
settings:
  work-name: {type: mandatory}
  issue-key: {type: optional}
work_settings:
  type: command_line_input
  input: [work-name, issue-key]
steps: [$work_settings]
""")
        for prefix in ((), ("run",)):
            with self.subTest(prefix=prefix):
                result = self.run_harness(*prefix, "--set", "work-name=review", "--set=issue-key=ABC-123")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Workflow complete.", result.stderr)

        with closing(sqlite3.connect(self.project / ".harness" / "db.sqlite3")) as database:
            rows = database.execute("""
                SELECT json_extract(settings, '$."work-name"'), json_extract(settings, '$."issue-key"')
                FROM run_settings
            """).fetchall()
        self.assertEqual(rows, [("review", "ABC-123"), ("review", "ABC-123")])

    def test_runs_store_state_in_the_invoking_project_and_accept_set_values(self):
        self.write_workflow("""\
settings:
  work-name:
    type: optional
work_settings:
  type: command_line_input
  input: [work-name]
steps: [$work_settings]
""")
        other = Path(self.directory) / "other-project"
        other.mkdir()
        (other / "workflow.yml").write_text(
            "settings: {}\nsteps: []\n", encoding="utf-8"
        )

        first = self.run_harness("--set", "work-name=review")
        second = self.run_harness(cwd=other)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        first_database = self.project / ".harness" / "db.sqlite3"
        second_database = other / ".harness" / "db.sqlite3"
        self.assertTrue(first_database.is_file())
        self.assertTrue(second_database.is_file())
        self.assertNotEqual(first_database.resolve(), second_database.resolve())
        first_locks = {path.name for path in first_database.with_name(".db.sqlite3.locks").iterdir()}
        second_locks = {path.name for path in second_database.with_name(".db.sqlite3.locks").iterdir()}
        self.assertEqual(len(first_locks), 1)
        self.assertEqual(len(second_locks), 1)
        self.assertTrue(first_locks.isdisjoint(second_locks))


class HarnessVersionResumeTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.project = Path(self.directory) / "project"
        self.project.mkdir()
        (self.project / "workflow.yml").write_text("settings: {}\nsteps: []\n", encoding="utf-8")

        started = self.run_harness()
        self.assertEqual(started.returncode, 0, started.stderr)
        self.database = self.project / ".harness" / "db.sqlite3"
        with closing(sqlite3.connect(self.database)) as connection:
            (self.run_id,) = connection.execute(
                "SELECT run_id FROM workflow_run ORDER BY rowid DESC"
            ).fetchone()

    def run_harness(self, *arguments):
        return subprocess.run(
            [sys.executable, str(CLI), *arguments], cwd=self.project,
            capture_output=True, text=True, timeout=10,
        )

    def test_resume_rejects_a_different_saved_version_without_changing_run_state(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE workflow_run SET status = 'running', finished_at = NULL, harness_version = ?",
                ("0.0.0",),
            )
            connection.commit()
        before = self.database.read_bytes()

        result = self.run_harness("resume", self.run_id)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0.0.0", result.stderr)
        self.assertIn(VERSION, result.stderr)
        self.assertEqual(self.database.read_bytes(), before)

    def test_resume_rejects_an_unknown_saved_version_without_changing_run_state(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE workflow_run SET status = 'running', finished_at = NULL, harness_version = NULL"
            )
            connection.commit()
        before = self.database.read_bytes()

        result = self.run_harness("resume", self.run_id)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("version", result.stderr.lower())
        self.assertIn("unknown", result.stderr.lower())
        self.assertEqual(self.database.read_bytes(), before)

    def test_resume_rejects_an_empty_saved_version_without_changing_run_state(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE workflow_run SET status = 'running', finished_at = NULL, harness_version = ''"
            )
            connection.commit()
        before = self.database.read_bytes()

        result = self.run_harness("resume", self.run_id)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("version", result.stderr.lower())
        self.assertIn("unknown", result.stderr.lower())
        self.assertEqual(self.database.read_bytes(), before)

 
class HarnessInstallationTests(unittest.TestCase):
    """Verify the installer's atomic public filesystem protocol offline."""

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.directory / "home"
        self.home.mkdir()
        self.python = self.directory / "python"
        self.python.write_text(FAKE_PYTHON.replace("__VERSION__", VERSION), encoding="utf-8")
        self.python.chmod(0o755)

    def source_tree(self, name):
        source = self.directory / name
        source.mkdir()
        shutil.copy2(PROJECT / "install.sh", source / "install.sh")
        shutil.copy2(PROJECT / "pyproject.toml", source / "pyproject.toml")
        shutil.copytree(PROJECT / "completions", source / "completions")
        return source

    def run_install(self, source, *, fail=False, python_version="3.15", python_command=None, answer="", **env):
        return subprocess.run(
            ["sh", str(source / "install.sh")], cwd=source, input=answer, capture_output=True, text=True,
            env={
                "HOME": str(self.home), "PATH": "/usr/bin:/bin", "PYTHON": str(python_command or self.python),
                "TEST_PYTHON": sys.executable,
                "FAIL_INSTALL": "1" if fail else "", "FAKE_PYTHON_VERSION": python_version,
                **env,
            },
        )

    @property
    def installed_command(self):
        return self.home / ".local" / "bin" / "harness"

    @property
    def zsh_completion(self):
        return self.home / ".local/share/zsh/site-functions/_harness"

    @property
    def bash_completion(self):
        return self.home / ".local/share/bash-completion/completions/harness.bash"

    def installed_completions(self):
        return [path.read_bytes() for path in (self.zsh_completion, self.bash_completion)]

    def revise_source_completions(self, source):
        for path in (source / "completions").glob("*/*"):
            with path.open("a", encoding="utf-8") as completion:
                completion.write("\n# Updated completion for tests\n")

    def test_checkout_and_extracted_source_archive_install_the_same_version(self):
        checkout = self.source_tree("checkout")
        from_checkout = self.run_install(checkout)
        self.assertEqual(from_checkout.returncode, 0, from_checkout.stderr)
        for path in (self.zsh_completion, self.bash_completion):
            self.assertIn(str(path), from_checkout.stdout)
        first_files = self.installed_completions()
        self.revise_source_completions(checkout)
        archive = shutil.make_archive(str(self.directory / "source"), "zip", checkout)
        extracted = self.directory / "extracted"
        shutil.unpack_archive(archive, extracted)

        from_archive = self.run_install(extracted, answer="yes\n")

        self.assertEqual(from_archive.returncode, 0, from_archive.stderr)
        self.assertIn(f"Reinstall Harness {VERSION}?", from_archive.stdout)
        for previous, latest in zip(first_files, self.installed_completions(), strict=True):
            self.assertNotEqual(previous, latest)
            self.assertIn(b"# Updated completion for tests", latest)
        result = subprocess.run(
            [str(self.installed_command), "--version"], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), VERSION)

    def test_installed_command_still_works_after_the_source_directory_is_deleted(self):
        source = self.source_tree("checkout")
        installed = self.run_install(source)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        shutil.rmtree(source)
        project = self.directory / "project"
        project.mkdir()

        result = subprocess.run(
            [str(self.installed_command), "init"], cwd=project,
            capture_output=True, text=True, check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((project / "workflow.yml").is_file())
        self.assertTrue(self.zsh_completion.is_file())
        self.assertTrue(self.bash_completion.is_file())
        for shell, arguments in (
            ("zsh", ["-dfc", 'fpath=("$1" $fpath); autoload -Uz compinit; compinit -D; [[ ${_comps[harness]} == _harness ]]',
                     "zsh", str(self.zsh_completion.parent)]),
            ("bash", ["--noprofile", "--norc", "-c", 'source "$1" && complete -p harness',
                      "bash", str(self.bash_completion)]),
        ):
            with self.subTest(shell=shell):
                if not (executable := shutil.which(shell)):
                    self.skipTest(f"{shell} is required to load the completion file")
                loaded = subprocess.run(
                    [executable, *arguments], cwd=project, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(loaded.returncode, 0, loaded.stderr)

    def test_missing_or_unsupported_python_reports_the_required_version(self):
        source = self.source_tree("checkout")
        for options in ({"python_version": "3.14"}, {"python_command": self.directory / "absent-python"}):
            with self.subTest(options=options):
                result = self.run_install(source, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Python 3.15.x is required", result.stderr)
                self.assertFalse(self.installed_command.exists())

    def test_failed_reinstall_leaves_the_working_command_available(self):
        source = self.source_tree("checkout")
        first = self.run_install(source)
        self.assertEqual(first.returncode, 0, first.stderr)
        old_target = self.installed_command.resolve()
        old_completions = self.installed_completions()
        self.revise_source_completions(source)

        failed = self.run_install(source, fail=True, answer="yes\n")

        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.installed_command.resolve(), old_target)
        self.assertEqual(self.installed_completions(), old_completions)
        environments = self.home / ".local" / "share" / "principal-dev-harness" / "venvs"
        self.assertEqual(
            [environment.resolve() for environment in environments.iterdir()],
            [old_target.parents[1]],
        )
        version = subprocess.run(
            [str(self.installed_command), "--version"], capture_output=True, text=True, check=False
        )
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertEqual(version.stdout.strip(), VERSION)

    def test_newer_checkout_replaces_the_installed_version_with_confirmation(self):
        source = self.source_tree("checkout")
        self.assertEqual(self.run_install(source).returncode, 0)
        old_command = self.installed_command.resolve()
        old_command.write_text("#!/bin/sh\nprintf '%s\\n' '0.0.0'\n", encoding="utf-8")

        upgraded = self.run_install(source, answer="yes\n")

        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        self.assertIn(f"Upgrade Harness from 0.0.0 to {VERSION}?", upgraded.stdout)
        self.assertNotEqual(self.installed_command.resolve(), old_command)

    def test_declined_or_unanswered_reinstall_keeps_the_installed_version(self):
        source = self.source_tree("checkout")
        self.assertEqual(self.run_install(source).returncode, 0)
        old_command = self.installed_command.resolve()
        old_completions = self.installed_completions()
        self.revise_source_completions(source)

        for answer in ("no\n", ""):
            with self.subTest(answer=answer):
                declined = self.run_install(source, answer=answer)
                self.assertEqual(declined.returncode, 0, declined.stderr)
                self.assertIn(f"Reinstall Harness {VERSION}?", declined.stdout)
                self.assertNotIn("Installed Principal Dev Harness", declined.stdout)
                self.assertEqual(self.installed_command.resolve(), old_command)
                self.assertEqual(self.installed_completions(), old_completions)

    def test_older_checkout_keeps_a_newer_install_without_prompting(self):
        source = self.source_tree("checkout")
        self.assertEqual(self.run_install(source).returncode, 0)
        old_command = self.installed_command.resolve()
        old_command.write_text("#!/bin/sh\nprintf '%s\\n' '999999.0.0'\n", encoding="utf-8")
        old_completions = self.installed_completions()
        self.revise_source_completions(source)

        downgrade = self.run_install(source, answer="yes\n", fail=True)

        self.assertEqual(downgrade.returncode, 0, downgrade.stderr)
        self.assertIn("A newer Harness version is already installed (999999.0.0)", downgrade.stdout)
        self.assertNotIn("[y/N]", downgrade.stdout)
        self.assertEqual(self.installed_command.resolve(), old_command)
        self.assertEqual(self.installed_completions(), old_completions)

    def test_completion_failure_warns_and_preserves_a_working_command(self):
        source = self.source_tree("checkout")
        self.assertEqual(self.run_install(source).returncode, 0)
        old_zsh_completion = self.zsh_completion.read_bytes()
        self.revise_source_completions(source)
        (source / "completions/zsh/_harness").unlink()

        result = self.run_install(source, answer="yes\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.zsh_completion), result.stderr)
        self.assertEqual(self.zsh_completion.read_bytes(), old_zsh_completion)
        self.assertIn(b"# Updated completion for tests", self.bash_completion.read_bytes())
        self.assertEqual(subprocess.check_output([self.installed_command, "--version"], text=True).strip(), VERSION)

    def test_install_preserves_shell_startup_files_and_custom_completions(self):
        source = self.source_tree("checkout")
        startup_file = self.home / ".zshrc"
        startup_file.write_text("# User settings\n", encoding="utf-8")
        self.zsh_completion.parent.mkdir(parents=True)
        self.zsh_completion.write_text("# User Zsh completion\n", encoding="utf-8")
        self.bash_completion.parent.mkdir(parents=True)
        self.bash_completion.symlink_to(self.directory / "custom-bash-completion")

        result = self.run_install(source)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.zsh_completion), result.stderr)
        self.assertIn(str(self.bash_completion), result.stderr)
        self.assertEqual(startup_file.read_text(encoding="utf-8"), "# User settings\n")
        self.assertEqual(self.zsh_completion.read_text(encoding="utf-8"), "# User Zsh completion\n")
        self.assertTrue(self.bash_completion.is_symlink())
        self.assertFalse((self.home / ".bashrc").exists())

    def test_bash_completion_uses_user_directory_before_data_directory(self):
        source = self.source_tree("checkout")
        custom_dir = self.home / "custom completions"
        data_dir = self.home / "xdg"
        result = self.run_install(source, XDG_DATA_HOME=str(data_dir), BASH_COMPLETION_USER_DIR=f"{custom_dir}:/unused")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((custom_dir / "completions/harness.bash").is_file())
        self.assertFalse((data_dir / "bash-completion").exists())

        result = self.run_install(source, answer="yes\n", XDG_DATA_HOME=str(data_dir))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((data_dir / "bash-completion/completions/harness.bash").is_file())
        self.assertFalse(self.bash_completion.exists())

    def test_install_adds_completion_to_the_oh_my_zsh_custom_directory(self):
        source = self.source_tree("checkout")
        default_oh_my_zsh = self.home / ".oh-my-zsh"
        relocated_oh_my_zsh = self.home / "oh my zsh"
        for directory in (default_oh_my_zsh, relocated_oh_my_zsh):
            directory.mkdir()
            (directory / "oh-my-zsh.sh").write_text("exit 99\n", encoding="utf-8")

        default = self.run_install(source)

        default_completion = default_oh_my_zsh / "custom/completions/_harness"
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn(str(default_completion), default.stdout)
        self.assertEqual(default_completion.read_bytes(), self.zsh_completion.read_bytes())

        custom_dir = self.home / "custom shell setup"
        relocated = self.run_install(source, answer="yes\n", ZSH=str(relocated_oh_my_zsh), ZSH_CUSTOM=str(custom_dir))

        relocated_completion = custom_dir / "completions/_harness"
        self.assertEqual(relocated.returncode, 0, relocated.stderr)
        self.assertIn(str(relocated_completion), relocated.stdout)
        self.assertEqual(relocated_completion.read_bytes(), self.zsh_completion.read_bytes())
        self.assertFalse((self.home / ".zshrc").exists())


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (PROJECT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )

    def workflow_script(self, name):
        section = self.workflow.split(f"      - name: {name}\n", 1)[1]
        section = section.split("\n      - ", 1)[0]
        script = section.split("        run: |\n", 1)[1]
        return "\n".join(line[10:] for line in script.splitlines() if line.startswith("          "))

    def stub_command(self, directory, name, contents):
        command = directory / name
        command.write_text("#!/bin/sh\n" + contents, encoding="utf-8")
        command.chmod(0o755)

    def test_manual_master_release_tags_the_tested_commit_and_publishes_notes(self):
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("github.ref == 'refs/heads/master'", self.workflow)
        self.assertIn("ref: ${{ github.sha }}", self.workflow)
        self.assertIn('gh release create "v$VERSION" --target "$TESTED_SHA" --generate-notes', self.workflow)

        with TemporaryDirectory() as directory:
            commands = Path(directory)
            release_log = commands / "release.log"
            self.stub_command(
                commands, "git",
                'case "$1" in rev-parse) printf "%s\\n" "$TESTED_SHA" ;; ls-remote) exit 2 ;; esac\n',
            )
            self.stub_command(commands, "gh", 'printf "%s\\n" "$*" > "$GH_RELEASE_LOG"\n')
            result = subprocess.run(
                ["sh", "-c", self.workflow_script("Publish the tested commit")], cwd=PROJECT,
                capture_output=True, text=True,
                env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}", "VERSION": VERSION,
                     "TESTED_SHA": "tested-sha", "GH_RELEASE_LOG": str(release_log)},
            )
            published = release_log.read_text(encoding="utf-8").strip()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            published,
            f"release create v{VERSION} --target tested-sha --generate-notes",
        )

    def test_release_refuses_wrong_version_or_existing_tag_before_publish(self):
        self.assertIn('test "$REQUESTED_VERSION" = "$package_version"', self.workflow)
        self.assertIn('Release tag v$VERSION already exists.', self.workflow)
        self.assertLess(
            self.workflow.index('test "$REQUESTED_VERSION" = "$package_version"'),
            self.workflow.index('gh release create "v$VERSION" --target "$TESTED_SHA" --generate-notes'),
        )

        wrong_branch = subprocess.run(
            ["sh", "-c", self.workflow_script("Require the master branch")], cwd=PROJECT,
            capture_output=True, text=True, env={**os.environ, "REF": "refs/heads/another-branch"},
        )
        with TemporaryDirectory() as directory:
            commands = Path(directory)
            self.stub_command(commands, "mise", 'shift 3\nexec "$TEST_PYTHON" "$@"\n')
            mismatch = subprocess.run(
                ["sh", "-c", self.workflow_script("Check requested version")], cwd=PROJECT,
                capture_output=True, text=True,
                env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}",
                     "TEST_PYTHON": sys.executable,
                     "REQUESTED_VERSION": "not-the-package-version"},
            )
            self.stub_command(commands, "git", 'exit 0\n')
            existing_tag = subprocess.run(
                ["sh", "-c", self.workflow_script("Reject an existing release tag")], cwd=PROJECT,
                capture_output=True, text=True,
                env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}", "VERSION": VERSION},
            )

        self.assertNotEqual(wrong_branch.returncode, 0)
        self.assertIn("from master", wrong_branch.stderr)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("differs from package version", mismatch.stderr)
        self.assertNotEqual(existing_tag.returncode, 0)
        self.assertIn("already exists", existing_tag.stderr)

    def test_failed_test_job_cannot_publish_a_tag_or_release(self):
        self.assertIn("needs: test", self.workflow)
        self.assertIn("needs.test.result == 'success'", self.workflow)
        self.assertLess(self.workflow.index("Run Python tests"), self.workflow.index("Publish the tested commit"))


if __name__ == "__main__":
    unittest.main()
