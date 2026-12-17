"""Tests for modwrap.utils."""

from __future__ import annotations

import sys

import pytest

from modwrap import ModuleWrapper, UnsatisfiedRequirementsError, iter_modules, list_modules


def test_list_modules(write_module, tmp_path):
    directory = tmp_path / "plugins"
    write_module("X = 1\n", name="alpha", directory=directory)
    write_module("X = 2\n", name="beta", directory=directory)
    (directory / "notes.txt").write_text("ignored", encoding="utf-8")
    (directory / "pkg").mkdir()

    wrappers = list_modules(directory)

    assert sorted(w.name for w in wrappers) == ["alpha", "beta"]
    assert all(isinstance(w, ModuleWrapper) for w in wrappers)


def test_iter_modules_is_lazy(write_module, tmp_path):
    directory = tmp_path / "plugins"
    write_module("X = 1\n", name="only", directory=directory)

    iterator = iter_modules(str(directory))

    assert "only" not in sys.modules
    assert [w.name for w in iterator] == ["only"]


def test_empty_directory(tmp_path):
    assert list_modules(tmp_path) == []


def test_not_a_directory(tmp_path):
    file = tmp_path / "file.py"
    file.write_text("", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        list_modules(file)
    with pytest.raises(NotADirectoryError):
        next(iter_modules(tmp_path / "missing"))


def test_options_are_passed_through(write_module, tmp_path, site_dir):
    directory = tmp_path / "plugins"
    write_module(
        '# /// script\n# dependencies = ["modwrap-test-absent"]\n# ///\nimport modwrap_test_absent\n',
        name="needs",
        directory=directory,
    )

    (wrapper,) = list_modules(directory, load=False)

    assert not wrapper.loaded
    assert wrapper.get_dependencies()["missing"] == ["modwrap_test_absent"]
    assert wrapper.get_dependencies()["unsatisfied"] == ["modwrap-test-absent"]

    with pytest.raises(ModuleNotFoundError):
        list_modules(directory, check_requirements=False)


def test_unsatisfied_module_propagates(write_module, tmp_path, site_dir):
    directory = tmp_path / "plugins"
    write_module(
        '# /// script\n# dependencies = ["modwrap-test-absent"]\n# ///\n',
        name="needs",
        directory=directory,
    )

    with pytest.raises(UnsatisfiedRequirementsError):
        list_modules(directory)
