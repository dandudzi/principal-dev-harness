# Principal Dev Harness

Principal Dev Harness coordinates coding workflows that help teams produce high-quality code. A workflow file defines how to combine small scripts and configure each step. Each script can run on its own.

The coordinator delegates coding tasks to existing agent harnesses such as Codex and OpenCode. Those harnesses manage their own model calls and tools.

Follow the [architecture rules](RULES.md).

## Run the workflow

After you set up the virtual environment and sign in to the Codex CLI, run `./harness` from the repository root. The example prompts for a work name and an optional issue key, then opens Codex in the same terminal. Work with Codex to write `problem_definition.md` under the run's `dir`. Exit Codex when the document is ready. The workflow continues automatically after a successful exit and a check of the document.

The terminal shows the run ID, the current step, and its elapsed time. If Codex exits before it produces the document, the workflow pauses and prints the resume command. Run `./harness history <run-id>` to read the saved run and step history.

Run `./harness resume <run-id>` to recover an unfinished run from the same checkout. Use the original workflow YAML and work files. Resume loads saved settings from SQLite, skips successful steps, and uses the existing files under `dir`. If an interactive result was saved, resume applies it. If the run is already active, the command exits immediately.

When you start a run, use `--set` for run settings or file paths. Supply credentials through the source the step normally uses.

## Run tests

From the repository root, use [mise](https://mise.jdx.dev/) to install Python. Install the project dependencies in a virtual environment and run the tests there.

```sh
mise install --locked
mise exec -- python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

Put Python scripts in `scripts/` and add test modules named `test_*.py` in `tests/`. The starter test checks that the scripts directory exists and that its Python files compile.

The test suite also checks that the pinned Python runtime can read TOML with `tomllib` and run a SQLite query with `sqlite3`.

GitHub Actions runs the same test command on pull requests and pushes to `master`.
