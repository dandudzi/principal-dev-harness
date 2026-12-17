import argparse
import fcntl
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .runtime import RUNTIME_DIRECTORY, harness_version, starter_resource
else:
    from runtime import RUNTIME_DIRECTORY, harness_version, starter_resource


def init_workflow() -> str:
    workflow = Path("workflow.yml")
    draft = NamedTemporaryFile(dir=workflow.parent, delete=False)
    draft_path = Path(draft.name)
    try:
        with draft:
            draft.write(starter_resource(workflow.name).read_bytes())
        try:
            os.link(draft_path, workflow)
        except FileExistsError:
            existing = workflow.lstat()
            if not workflow.is_file():
                raise OSError("workflow.yml must be a regular file.")
            try:
                answer = input("Replace existing workflow.yml with the starter? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                return "Kept existing"

            current = workflow.lstat()
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
                existing.st_dev, existing.st_ino, existing.st_ctime_ns,
            ):
                raise OSError("workflow.yml changed while the prompt was open.")
            os.replace(draft_path, workflow)
            return "Replaced"
        return "Created"
    finally:
        draft_path.unlink(missing_ok=True)


def update_gitignore() -> bool:
    entries = (b".plans/", b".harness/", b"workflow.md")
    # Lock the file through the append so concurrent init calls add one copy.
    with open(".gitignore", "a+b", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o666)) as ignore:
        fcntl.flock(ignore.fileno(), fcntl.LOCK_EX)
        ignore.seek(0)
        contents = ignore.read()
        existing = {line.removeprefix(b"/").rstrip(b" ") for line in contents.splitlines()}
        missing = [
            b"/" + entry for entry in entries
            if entry not in existing and entry.removesuffix(b"/") not in existing
        ]
        if not missing:
            return False
        newline = b"\r\n" if b"\r\n" in contents else b"\n"
        prefix = newline if contents and not contents.endswith(b"\n") else b""
        ignore.write(prefix + newline.join(missing) + newline)
    return True


def main() -> None:
    command, *arguments = sys.argv[1:] or [""]
    explicit_run = command == "run"
    description = "Run workflow.yml in the current directory."
    if not explicit_run:
        description += (
            "\n\n"
            "Commands\n"
            "  run               Run workflow.yml in the current directory.\n"
            "  init              Create a starter workflow.yml.\n"
            "  history <run-id>  Show saved run and step history.\n"
            "  list session      Show up to 10 recent resumable workflow runs.\n"
            "  resume <run-id>   Continue an unfinished run."
        )
    parser = argparse.ArgumentParser(
        prog="harness run" if explicit_run else "harness",
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=harness_version())
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")

    scripts = {"history": "run_history.py", "list": "list_sessions.py", "resume": "resume_workflow.py"}
    if command in scripts:
        os.execv(sys.executable, [sys.executable, str(RUNTIME_DIRECTORY / scripts[command]), *arguments])
    if command == "init":
        init_parser = argparse.ArgumentParser(
            prog="harness init",
            description="Create a starter workflow.yml and add local Git ignore rules. Ask before replacing an existing workflow.yml.",
        )
        init_parser.parse_args(arguments)
        try:
            workflow_action = init_workflow()
            updated = update_gitignore()
        except OSError as error:
            init_parser.exit(1, f"Could not initialize project. {error}\n")
        except KeyboardInterrupt:
            init_parser.exit(130, "\nInitialization interrupted.\n")
        print(f"{workflow_action} workflow.yml.")
        if updated:
            print("Updated .gitignore.")
        return

    options = parser.parse_args(arguments if explicit_run else None)
    os.execv(sys.executable, [
        sys.executable, str(RUNTIME_DIRECTORY / "main.py"),
        *(f"--set={value}" for value in options.set),
    ])


if __name__ == "__main__":
    main()
