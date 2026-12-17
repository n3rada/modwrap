# modwrap/utils.py

"""Helpers for wrapping every module in a directory."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from .module import ModuleWrapper


def iter_modules(
    directory: str | Path,
    *,
    allow_large_file: bool = False,
    check_requirements: bool = True,
    load: bool = True,
) -> Iterator[ModuleWrapper]:
    """Lazily wrap every Python file (``.py``) in a directory.

    Each file is wrapped only when the iterator reaches it, which is useful
    for large directories or when not every module is needed. Iteration
    stops at the first file whose wrapper raises; pass ``load=False`` to
    inspect every module (e.g. with ModuleWrapper.get_dependencies()) before
    deciding which to load.

    Args:
        directory: Path to the directory containing Python module files.
        allow_large_file: Passed to ModuleWrapper.
        check_requirements: Passed to ModuleWrapper.
        load: Passed to ModuleWrapper.

    Yields:
        A wrapper for each Python file found.

    Raises:
        NotADirectoryError: If the path is not a directory.
        Exception: Anything ModuleWrapper raises for a file, such as
            UnsatisfiedRequirementsError or MissingImportsError.
    """
    dir_path = Path(directory).expanduser().resolve()
    if not dir_path.is_dir():
        raise NotADirectoryError(f"{dir_path} is not a directory.")

    for file in dir_path.iterdir():
        if file.is_file() and file.suffix == ".py":
            yield ModuleWrapper(
                file,
                allow_large_file=allow_large_file,
                check_requirements=check_requirements,
                load=load,
            )


def list_modules(
    directory: str | Path,
    *,
    allow_large_file: bool = False,
    check_requirements: bool = True,
    load: bool = True,
) -> list[ModuleWrapper]:
    """Wrap every Python file (``.py``) in a directory.

    Unlike iter_modules(), every file is wrapped before returning, which is
    useful when random access or multiple passes are needed.

    Args:
        directory: Path to the directory containing Python module files.
        allow_large_file: Passed to ModuleWrapper.
        check_requirements: Passed to ModuleWrapper.
        load: Passed to ModuleWrapper.

    Returns:
        A wrapper for each Python file found.

    Raises:
        NotADirectoryError: If the path is not a directory.
        Exception: Anything ModuleWrapper raises for a file, such as
            UnsatisfiedRequirementsError or MissingImportsError.
    """
    return list(
        iter_modules(
            directory,
            allow_large_file=allow_large_file,
            check_requirements=check_requirements,
            load=load,
        )
    )
