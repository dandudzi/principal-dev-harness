import errno
import fcntl
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


class RunLockError(RuntimeError):
    """The runner could not acquire the run's local lock."""

    def __init__(self, message: str, path: Path):
        super().__init__(message)
        self.path = path


def _lock_path(database_path: Path, run_id: str, *, interactive: bool = False) -> Path:
    directory = database_path.with_name(f".{database_path.name}.locks")
    identifier = sha256(run_id.encode("utf-8")).hexdigest()
    return directory / (f"interactive-{identifier}" if interactive else identifier)


def run_is_active(database_path: Path, run_id: str) -> bool:
    """Check both existing run locks without creating files."""
    for path, lock in (
        (_lock_path(database_path, run_id, interactive=True), fcntl.flock),
        (_lock_path(database_path, run_id), fcntl.lockf),
    ):
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            continue
        with handle:
            try:
                lock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    return True
                raise
    return False


@contextmanager
def lock_run(database_path: Path, run_id: str):
    path = _lock_path(database_path, run_id)
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        handle = path.open("a")
    except OSError as error:
        raise RunLockError("Could not open the workflow run lock.", path) from error

    # Keep the file in place so every process locks the same file.
    with handle:
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise RunLockError("Workflow run is active.", path) from error
            raise RunLockError("Could not acquire the workflow run lock.", path) from error
        yield


@contextmanager
def guard_interactive_run(database_path: Path, run_id: str):
    """Hold a per-run flock that a foreground harness process inherits.

    Codex inherits this separate flock so the run stays guarded if the launcher exits.
    """
    path = _lock_path(database_path, run_id, interactive=True)
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        handle = path.open("a")
    except OSError as error:
        raise RunLockError("Could not open the interactive workflow lock.", path) from error

    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise RunLockError("Interactive workflow run is active.", path) from error
            raise RunLockError("Could not acquire the interactive workflow lock.", path) from error
        yield handle
