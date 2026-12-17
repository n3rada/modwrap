"""Shared fixtures for the modwrap test suite."""

from __future__ import annotations

import importlib
import sys
import textwrap
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pytest

WriteModule = Callable[..., Path]
InstallDistribution = Callable[..., Path]


@pytest.fixture
def write_module(tmp_path: Path) -> WriteModule:
    """Return a factory that writes a Python source file into a temp directory.

    The source is dedented and stripped of its leading newline, so tests can
    write it as an indented triple-quoted string.

    Args:
        tmp_path: Per-test temporary directory.

    Returns:
        ``write(source, name="mod", directory=None, encoding="utf-8",
        newline="\\n") -> Path``.
    """
    modules = tmp_path / "modules"
    modules.mkdir()

    def write(
        source: str,
        name: str = "mod",
        directory: Path | None = None,
        encoding: str = "utf-8",
        newline: str = "\n",
    ) -> Path:
        target = directory or modules
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{name}.py"
        text = textwrap.dedent(source).lstrip("\n")
        with path.open("w", encoding=encoding, newline=newline) as f:
            f.write(text)
        return path

    return write


@pytest.fixture
def site_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a temporary directory prepended to ``sys.path``.

    Args:
        tmp_path: Per-test temporary directory.
        monkeypatch: Restores ``sys.path`` after the test.

    Returns:
        The directory, which importlib's path finders and
        ``importlib.metadata`` both search.
    """
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    return site


@pytest.fixture
def install_distribution(site_dir: Path) -> InstallDistribution:
    """Return a factory that fakes an installed distribution.

    Only ``*.dist-info/METADATA`` is written: the distribution is visible to
    ``importlib.metadata`` but provides no importable module.

    Args:
        site_dir: Directory on ``sys.path`` to install into.

    Returns:
        ``install(name, version, requires=(), extras=()) -> Path``.
    """

    def install(
        name: str,
        version: str,
        requires: Iterable[str] = (),
        extras: Iterable[str] = (),
    ) -> Path:
        dist_info = site_dir / f"{name.replace('-', '_')}-{version}.dist-info"
        dist_info.mkdir()
        lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
        lines += [f"Provides-Extra: {extra}" for extra in extras]
        lines += [f"Requires-Dist: {requirement}" for requirement in requires]
        (dist_info / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
        importlib.invalidate_caches()
        return dist_info

    return install


@pytest.fixture(autouse=True)
def _isolate_sys_modules(tmp_path: Path) -> Iterator[None]:
    """Remove modules loaded from the test's temp directory after each test.

    Only modules whose file lives under ``tmp_path`` are removed, so library
    modules imported lazily during a test keep a single identity.

    Args:
        tmp_path: Per-test temporary directory.

    Yields:
        None.
    """
    before = set(sys.modules)
    yield
    root = str(tmp_path.resolve())
    for name in set(sys.modules) - before:
        module_file = getattr(sys.modules[name], "__file__", None) or ""
        if module_file.startswith(root):
            del sys.modules[name]
