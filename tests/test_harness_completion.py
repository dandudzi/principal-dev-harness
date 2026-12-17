import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


PROJECT = Path(__file__).resolve().parents[1]
PROMPT = b"completion-test> "
REPORT = re.compile(rb"\r?\nHARNESS_BUFFER\[(.*?)\]\r?\n")
TERMINAL_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

BASH_STARTUP = r"""
PS1='completion-test> '
source {completion}
report_buffer() {{
    printf '\nHARNESS_BUFFER[%s]\n' "$1"
}}
# Bash 3.2 does not expose READLINE_LINE to bind -x.
bind "\"\\C-x\\C-a\": \"\\C-areport_buffer '\\C-e'\\C-m\""
bind 'set show-all-if-ambiguous on'
"""

ZSH_STARTUP = """
PS1='completion-test> '
fpath=({completion_dir} $fpath)
autoload -Uz compinit
compinit -D
report_buffer() {
    printf '\\nHARNESS_BUFFER[%s]\\n' "$BUFFER"
    BUFFER=''
}
zle -N report_buffer
bindkey '^X^A' report_buffer
"""


class HarnessCompletionTests(unittest.TestCase):
    @contextmanager
    def terminal(self, shell):
        if not (executable := shutil.which(shell)):
            self.skipTest(f"{shell} is required for this completion check")

        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            if shell == "bash":
                startup = root / "bashrc"
                completion = PROJECT / "completions/bash/harness.bash"
                startup.write_text(BASH_STARTUP.format(completion=shlex.quote(str(completion))), encoding="utf-8")
                arguments = ["--noprofile", "--rcfile", str(startup), "-i"]
            else:
                startup = root / ".zshrc"
                completion_dir = shlex.quote(str(PROJECT / "completions/zsh"))
                startup.write_text(ZSH_STARTUP.replace("{completion_dir}", completion_dir), encoding="utf-8")
                arguments = ["-di"]

            master, slave = pty.openpty()
            try:
                with subprocess.Popen(
                    [executable, *arguments], cwd=project, stdin=slave, stdout=slave, stderr=slave,
                    env={"HOME": directory, "PATH": os.defpath, "ZDOTDIR": directory, "TERM": "xterm"},
                ) as child:
                    try:
                        self.read_terminal(master, lambda data: PROMPT in data)
                        yield master, project
                    finally:
                        if child.poll() is None:
                            child.kill()
            finally:
                os.close(master)
                os.close(slave)

    def read_terminal(self, master, ready):
        output = bytearray()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], max(0, deadline - time.monotonic()))
            if readable:
                output.extend(os.read(master, 8192))
                if ready(output):
                    return output
        self.fail(f"Shell did not report completion. Terminal output: {output!r}")

    def complete(self, master, command, *, list_matches=False):
        tabs = b"\t\t" if list_matches else b"\t"
        os.write(master, command.encode() + tabs + b"\x18\x01")
        output = self.read_terminal(master, REPORT.search)
        report = REPORT.search(output)
        suggestions = TERMINAL_ESCAPE.sub("", output[:report.start()].decode(errors="replace"))
        return report.group(1).decode().rstrip(), suggestions

    def test_shells_filter_top_level_commands_in_an_empty_project(self):
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell), self.terminal(shell) as (master, project):
                _, all_commands = self.complete(master, "harness ", list_matches=True)
                for command in ("run", "init", "history", "list", "resume"):
                    self.assertRegex(all_commands, rf"\b{command}\b")
                _, partial = self.complete(master, "harness r", list_matches=True)
                self.assertRegex(partial, r"\brun\b")
                self.assertRegex(partial, r"\bresume\b")
                self.assertNotRegex(partial, r"\binit\b")
                self.assertEqual(list(project.iterdir()), [])

    def test_shells_suggest_contextual_options_and_list_session(self):
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell), self.terminal(shell) as (master, _):
                for prefix in ("harness ", "harness run "):
                    for option in ("--set", "--version", "--help"):
                        with self.subTest(prefix=prefix, option=option):
                            buffer, _ = self.complete(master, prefix + option[:3])
                            self.assertEqual(buffer, prefix + option)
                buffer, _ = self.complete(master, "harness list s")
                self.assertEqual(buffer, "harness list session")
                for command in ("init", "history", "list", "resume"):
                    _, options = self.complete(master, f"harness {command} -", list_matches=True)
                    self.assertIn("--help", options)
                    self.assertIn("-h", options)
                    self.assertNotIn("--set", options)
                    self.assertNotIn("--version", options)
                    self.assertNotIn("--automatic", options)

    def test_zsh_displays_descriptions_for_commands_options_and_session(self):
        with self.terminal("zsh") as (master, _):
            for prefix, rows in (
                ("harness ", (
                    ("run", "Start the workflow in this directory"),
                    ("init", "Create a starter workflow.yml"),
                    ("history", "Show saved run and step history"),
                    ("list", "List resumable workflow runs"),
                    ("resume", "Continue an unfinished run"),
                )),
                ("harness run -", (
                    ("-h", "Show help and exit"),
                    ("--help", "Show help and exit"),
                    ("--version", "Show the Harness version"),
                    ("--set", "Set a run value as NAME=VALUE"),
                )),
                ("harness list ", (("session", "Show up to 10 recent resumable runs"),)),
            ):
                _, suggestions = self.complete(master, prefix, list_matches=True)
                displayed = {}
                for line in suggestions.splitlines():
                    candidates, separator, label = line.partition(" -- ")
                    if separator:
                        displayed.update(dict.fromkeys(candidates.split(), label.strip()))
                for token, description in rows:
                    with self.subTest(prefix=prefix, token=token):
                        self.assertEqual(displayed.get(token), description)

    def test_shells_leave_set_values_to_the_user_and_accept_more_options(self):
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell), self.terminal(shell) as (master, _):
                for partial in ("--set --s", "--set=--s", "--set name=--s"):
                    with self.subTest(partial=partial):
                        buffer, _ = self.complete(master, f"harness run {partial}")
                        self.assertEqual(buffer, f"harness run {partial}")
                for setting in ("--set name=value", "--set=name=value"):
                    buffer, _ = self.complete(master, f"harness run {setting} --s")
                    self.assertEqual(buffer, f"harness run {setting} --set")
