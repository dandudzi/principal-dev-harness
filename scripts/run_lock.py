import errno
import fcntl
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


class RunLockError(RuntimeError):
    """The runner could not acquire the run's local lock."""


@contextmanager
def lock_run(database_path: Path, run_id: str):
    lock_directory = database_path.with_name(f".{database_path.name}.locks")
    lock_name = sha256(run_id.encode("utf-8")).hexdigest()
    try:
        lock_directory.mkdir(mode=0o700, exist_ok=True)
        handle = (lock_directory / lock_name).open("a")
    except OSError as error:
        raise RunLockError("Could not open the workflow run lock.") from error

    # Keep the file in place so every process locks the same file.
    with handle:
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise RunLockError("Workflow run is active.") from error
            raise RunLockError("Could not acquire the workflow run lock.") from error
        yield


@contextmanager
def guard_interactive_run(database_path: Path, run_id: str):
    """Hold a per-run flock that a foreground harness process inherits.

    Codex inherits this separate flock so the run stays guarded if the launcher exits.
    """
    lock_directory = database_path.with_name(f".{database_path.name}.locks")
    lock_name = sha256(run_id.encode("utf-8")).hexdigest()
    try:
        lock_directory.mkdir(mode=0o700, exist_ok=True)
        handle = (lock_directory / f"interactive-{lock_name}").open("a")
    except OSError as error:
        raise RunLockError("Could not open the interactive workflow lock.") from error

    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                raise RunLockError("Interactive workflow run is active.") from error
            raise RunLockError("Could not acquire the interactive workflow lock.") from error
        yield handle
