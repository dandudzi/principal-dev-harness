import tomllib
from importlib.metadata import version
from pathlib import Path


RUNTIME_DIRECTORY = Path(__file__).resolve().parent
SOURCE_CHECKOUT = RUNTIME_DIRECTORY.name == "scripts"


def harness_version() -> str:
    if SOURCE_CHECKOUT:
        with (RUNTIME_DIRECTORY.parent / "pyproject.toml").open("rb") as metadata:
            return tomllib.load(metadata)["project"]["version"]
    return version("principal-dev-harness")


def require_harness_version(saved_version: str | None) -> None:
    if not saved_version:
        raise ValueError("The run has no recorded harness version.")
    installed = harness_version()
    if saved_version != installed:
        raise ValueError(f"Harness version mismatch. Run requires {saved_version}, installed version is {installed}.")


def starter_resource(name: str) -> Path:
    directory = RUNTIME_DIRECTORY.parent / "examples" if SOURCE_CHECKOUT else RUNTIME_DIRECTORY / "resources"
    return directory / name
