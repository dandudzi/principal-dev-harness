# Principal Dev Harness

Principal Dev Harness coordinates coding workflows that help teams produce high-quality code. A workflow file defines how to combine small scripts and configure each step. Each script can run on its own.

The coordinator delegates coding tasks to existing agent harnesses such as Codex and OpenCode. Those harnesses manage their own model calls and tools.

Follow the [architecture rules](RULES.md).

## Install

Install from a tagged checkout or an extracted GitHub source ZIP. The installer uses your Python `3.15.x` to create a virtual environment under `~/.local/share/principal-dev-harness/`. After verification, it points `~/.local/bin/harness` at the new command. A failed reinstall leaves the previous command active.

The installer asks before upgrading or reinstalling Harness. Press Enter to keep the current version. If you already have a newer version, the installer displays both versions and exits.

```sh
python3 --version
./install.sh
```

If the installer reports that `~/.local/bin` is absent from `PATH`, add it in your shell configuration. Set `PYTHON` when the required Python executable has another name.

### Enable shell completion

The installer copies completion files for Zsh and Bash and prints their paths. It preserves any custom Harness completion files and leaves your shell startup files under your control.

- **Oh My Zsh.** Open a new shell after installation. The installer places completion in the custom completion directory. If you use custom paths, export `ZSH` and `ZSH_CUSTOM` before you run the installer. [Oh My Zsh settings](https://github.com/ohmyzsh/ohmyzsh/wiki/Settings)
- **Other Zsh setups.** If your shell already loads `~/.local/share/zsh/site-functions`, open a new shell. Otherwise, add this line before the existing `compinit` call in your Zsh startup configuration.

  ```zsh
  fpath=("$HOME/.local/share/zsh/site-functions" "${fpath[@]}")
  ```

  If you do not already use `compinit`, add these two lines after the `fpath` line.

  ```zsh
  autoload -Uz compinit
  compinit
  ```

- **Bash.** If `bash-completion` is enabled, open a new shell. Otherwise, source the completion file from your Bash startup configuration. Use the printed path if you set `BASH_COMPLETION_USER_DIR` or `XDG_DATA_HOME`.

  ```bash
  source "$HOME/.local/share/bash-completion/completions/harness.bash"
  ```

Type `harness r` and press Tab twice to see `run` and `resume`. Type `harness list s` and press Tab to complete `session`.

## Start a project

Install and configure Codex separately. Make the `grilling` skill available to Codex to run the starter workflow. In the project directory, run this command to create the starter workflow and add local Git ignore rules. If `workflow.yml` already exists, Harness asks before replacing it with the starter. Press Enter to keep the current workflow and add any missing ignore rules.

```sh
harness init
```

The starter keeps run files under `./.plans/`. Use `harness run` or `harness` from the project directory. Both forms require `workflow.yml` there and validate it before creating local state. Steps and the agent harness start in that directory. Custom script and template paths are relative to the workflow file. SQLite and run locks are stored in `./.harness/`. `harness init` adds these rules to the project's `.gitignore`.

```gitignore
/.plans/
/.harness/
/workflow.md
```

The first step validates the workflow YAML and required skills. Existing workflows that omit the validation step still get these startup checks. The example then prompts for a work name and an optional issue key. Work with Codex to write `articulated_problem.md` under the run's `dir`, then exit Codex. Harness checks the file and starts a fresh Codex session in the same terminal. That session uses `grilling` and the articulated problem to write `problem_definition.md`.

Define reusable Codex agents under `settings.agents` and refer to them by name in interactive steps, for example `agent: default`. Each agent has a unique `name` and `harness: codex`. The optional `model`, `reasoning-level`, `mode`, and `approval` fields apply to that Codex session. Set `mode: fast` to request Fast mode. Use `approval: auto_review` or `approval: user` to choose who reviews eligible requests under the active Codex approval policy. Omit a field to let Codex select its value.

The terminal shows the run ID, the current step, and its elapsed time. Harness checks the next step's inputs before launch and the current step's outputs after a clean exit. If an item is unavailable, you can retry from the step that produces it, accept its absence for the rest of the run, or pause. An approved retry reruns the workflow from the displayed step and uses the existing work files. Harness offers up to three approved retries for the same error at the same step.

Run `harness list session` to see up to ten resumable runs in the current project, ordered by most recent saved activity. The list shows runs from the installed Harness version with unchanged workflow files. It skips completed runs and runs that are still active.

Run `harness resume <run-id>` to recover an unfinished run from the same project and harness version. Use the original workflow YAML and work files. Resume loads saved settings from SQLite, skips successful steps, and uses the existing files under `dir`. If an interactive result was saved, resume applies it. If the run is already active, the command exits immediately. Use `harness history <run-id>` to read saved run and step history. Use `harness --version` outside a project to check the installed version.

A new run or a compatible resume applies pending SQLite migrations to the project database. An older harness reports an error if the database schema is newer than it supports. A root-level `db.sqlite3` from a development checkout stays in its original location.

When you start a run, use `--set` for run settings or file paths. Supply credentials through the source the step normally uses.

## Run tests

From the repository root, use [mise](https://mise.jdx.dev/) to install Python. Install the package and its dependencies in a virtual environment and run the tests there.

```sh
mise install --locked
mise exec -- python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

Put Python scripts in `scripts/` and add test modules named `test_*.py` in `tests/`. The starter test checks that the scripts directory exists and that its Python files compile.

Install Zsh and Bash to run the interactive completion tests for both shells.

The test suite also checks that the pinned Python runtime can read TOML with `tomllib` and run a SQLite query with `sqlite3`.

GitHub Actions runs the same test command on pull requests and pushes to `master`.

## Release

Set the version in `pyproject.toml`. Before release, run the tests on this Mac with the install check enabled. It installs from a source directory and an extracted ZIP in a temporary user account directory. It verifies the installed command and starter after removing both sources, and exercises the terminal handoff with a Codex test double. Also run the starter locally with a signed-in Codex CLI. Push the tested commit to `master` through the normal review process.

```sh
mise install --locked
mise exec -- python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
HARNESS_INSTALL_E2E=1 .venv/bin/python -m unittest discover -s tests -v
```

In GitHub Actions, manually run the `Release` workflow from `master` and enter the exact `pyproject.toml` version without a `v` prefix. The workflow checks out the dispatch SHA, verifies the version and tests with read-only access, then only its publish job receives `contents: write`. That job tags the tested SHA and generates the GitHub release notes. It stops if the branch, version, or tag is invalid.
