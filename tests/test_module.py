"""Tests for modwrap.module.ModuleWrapper."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from modwrap import (
    MissingImportsError,
    ModuleWrapper,
    ScriptMetadataError,
    UnsatisfiedRequirementsError,
)

SAMPLE = '''
import json
from typing import Optional


class Base:
    """Base class."""


class Shell(Base):
    """Run commands."""

    def run(self, command: str, timeout: float = 5.0) -> str:
        """Run a command.

        Longer description.
        """
        return command


class Other:
    pass


def execute(command: str, timeout: Optional[float] = None) -> str:
    """Execute a command.

    Returns the command unchanged.
    """
    return command


def undocumented(x, y=2):
    return x + y


NOT_CALLABLE = 42
'''


@pytest.fixture
def sample(write_module) -> ModuleWrapper:
    """Return a wrapper around SAMPLE.

    Args:
        write_module: Source file factory.

    Returns:
        The loaded wrapper.
    """
    return ModuleWrapper(write_module(SAMPLE, name="sample"))


class TestConstruction:
    """Path validation, decoding and loading."""

    def test_loads_module(self, write_module):
        path = write_module("VALUE = 1\n", name="loads")
        wrapper = ModuleWrapper(path)

        assert wrapper.module.VALUE == 1
        assert wrapper.name == "loads"
        assert wrapper.path == path.resolve()
        assert wrapper.source == "VALUE = 1\n"
        assert sys.modules["loads"] is wrapper.module
        assert repr(wrapper) == f"ModuleWrapper(path={path.resolve()}, name='loads')"
        assert str(wrapper) == str(path.resolve())

    def test_accepts_str_path(self, write_module):
        assert ModuleWrapper(str(write_module("X = 1\n"))).module.X == 1

    def test_rejects_non_path(self):
        with pytest.raises(TypeError):
            ModuleWrapper(42)

    def test_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ModuleWrapper(tmp_path / "nope.py")

    def test_directory(self, tmp_path):
        with pytest.raises(IsADirectoryError):
            ModuleWrapper(tmp_path)

    def test_too_large(self, write_module, monkeypatch):
        monkeypatch.setattr(ModuleWrapper, "MAX_BYTES", 10)
        path = write_module("VALUE = 'more than ten bytes'\n")

        with pytest.raises(ValueError, match="too large"):
            ModuleWrapper(path)
        assert ModuleWrapper(path, allow_large_file=True).module.VALUE

    def test_syntax_error(self, write_module):
        with pytest.raises(ValueError, match="syntax"):
            ModuleWrapper(write_module("def broken(:\n"))

    def test_undecodable(self, write_module):
        path = write_module("X = 1\n")
        path.write_bytes(b"X = '\xff\xfe'\n")
        with pytest.raises(ValueError, match="encoding"):
            ModuleWrapper(path)

    def test_encoding_declaration(self, write_module):
        path = write_module("# -*- coding: latin-1 -*-\nX = 'caf\u00e9'\n", encoding="latin-1")
        assert ModuleWrapper(path).module.X == "caf\u00e9"

    def test_utf8_bom(self, write_module):
        path = write_module("X = 1\n", encoding="utf-8-sig")
        assert ModuleWrapper(path).source == "X = 1\n"

    def test_failed_execution_is_removed_from_sys_modules(self, write_module):
        path = write_module("raise RuntimeError('boom')\n", name="explodes")

        with pytest.raises(RuntimeError, match="boom"):
            ModuleWrapper(path)
        assert "explodes" not in sys.modules

    def test_failed_execution_restores_previous_module(self, write_module):
        path = write_module("X = 1\n", name="replaced")
        first = ModuleWrapper(path).module
        write_module("raise RuntimeError('boom')\n", name="replaced")

        with pytest.raises(RuntimeError):
            ModuleWrapper(path)
        assert sys.modules["replaced"] is first

    def test_module_name_in_project_src_layout(self, tmp_path):
        project = tmp_path / "project"
        package = project / "src" / "pkg"
        package.mkdir(parents=True)
        (project / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (package / "plugin.py").write_text("X = 1\n", encoding="utf-8")

        wrapper = ModuleWrapper(package / "plugin.py")

        assert wrapper.module.__name__ == "pkg.plugin"
        assert wrapper.name == "plugin"

    def test_module_name_in_flat_project(self, tmp_path):
        project = tmp_path / "project"
        (project / "plugins").mkdir(parents=True)
        (project / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (project / "plugins" / "flat.py").write_text("X = 1\n", encoding="utf-8")

        assert ModuleWrapper(project / "plugins" / "flat.py").module.__name__ == "plugins.flat"


class TestCallables:
    """Callable lookup and validation."""

    def test_get_callable(self, sample):
        assert sample.get_callable("execute")("id") == "id"

    def test_get_method(self, sample):
        assert sample.get_callable("Shell.run")(None, "id") == "id"

    def test_get_callable_not_callable(self, sample):
        with pytest.raises(TypeError):
            sample.get_callable("NOT_CALLABLE")

    def test_get_callable_missing(self, sample):
        with pytest.raises(TypeError):
            sample.get_callable("nope")

    def test_get_method_missing_class(self, sample):
        with pytest.raises(AttributeError):
            sample.get_callable("Nope.run")

    def test_has_callable(self, sample):
        assert sample.has_callable("execute")
        assert sample.has_callable("Shell.run")
        assert not sample.has_callable("NOT_CALLABLE")
        assert not sample.has_callable("Nope.run")

    def test_validate_args(self, sample):
        sample.validate_args("execute", ["command", "timeout"])
        sample.validate_args("Shell.run", ["command"])
        with pytest.raises(TypeError, match="Missing expected argument: nope"):
            sample.validate_args("execute", ["nope"])

    def test_has_args(self, sample):
        assert sample.has_args("execute", ["command"])
        assert not sample.has_args("execute", ["nope"])
        assert not sample.has_args("missing", ["command"])

    def test_validate_signature_dict(self, sample):
        sample.validate_signature("Shell.run", {"command": str, "timeout": float})
        with pytest.raises(TypeError, match="Bad type for command"):
            sample.validate_signature("execute", {"command": int})
        with pytest.raises(TypeError, match="Missing parameter: nope"):
            sample.validate_signature("execute", {"nope": str})

    def test_validate_signature_list(self, sample):
        sample.validate_signature("execute", ["command", ("command", str)])
        with pytest.raises(TypeError, match="Bad type"):
            sample.validate_signature("execute", [("command", bytes)])
        with pytest.raises(TypeError, match="Missing parameter"):
            sample.validate_signature("execute", ["nope"])

    def test_validate_signature_bad_expected(self, sample):
        with pytest.raises(TypeError, match="dict or list"):
            sample.validate_signature("execute", "command")

    def test_has_signature(self, sample):
        assert sample.has_signature("execute", {"command": str})
        assert not sample.has_signature("execute", {"command": int})


class TestIntrospection:
    """Classes, docstrings and signatures."""

    def test_get_class_by_name(self, sample):
        assert sample.get_class("Shell").__name__ == "Shell"
        assert sample.get_class("Nope") is None

    def test_get_class_by_base(self, sample):
        base = sample.get_class("Base")
        assert sample.get_class(must_inherit=base).__name__ == "Base"
        assert sample.get_class("Other", must_inherit=base) is None

    def test_get_class_ignores_imported_classes(self, write_module):
        wrapper = ModuleWrapper(write_module("from collections import OrderedDict\n"))
        assert wrapper.get_class() is None
        assert wrapper.get_class("OrderedDict") is None

    def test_get_doc(self, sample):
        assert sample.get_doc("execute") == "Execute a command.\n\nReturns the command unchanged."
        assert sample.get_doc("Shell.run").startswith("Run a command.")
        assert sample.get_doc("undocumented") is None

    def test_get_doc_summary(self, sample):
        assert sample.get_doc_summary("execute") == "Execute a command."
        assert sample.get_doc_summary("undocumented") is None

    def test_get_signature(self, sample):
        assert sample.get_signature("undocumented") == {
            "x": {"type": "Any", "default": None},
            "y": {"type": "Any", "default": 2},
        }
        sig = sample.get_signature("Shell.run")
        assert list(sig) == ["command", "timeout"]
        assert sig["command"] == {"type": str(str), "default": None}
        assert sig["timeout"]["default"] == 5.0


class TestScriptMetadata:
    """PEP 723 metadata read and enforced at load time."""

    def test_no_metadata(self, sample):
        assert sample.script_metadata is None

    def test_metadata_exposed(self, write_module, install_distribution):
        install_distribution("fakepkg", "1.0")
        path = write_module('''
            # /// script
            # requires-python = ">=3.11"
            # dependencies = ["fakepkg>=1"]
            # [tool.toboggan]
            # kind = "shell"
            # ///
            X = 1
        ''')
        meta = ModuleWrapper(path).script_metadata

        assert [str(r) for r in meta.dependencies] == ["fakepkg>=1"]
        assert str(meta.requires_python) == ">=3.11"
        assert meta.tool == {"toboggan": {"kind": "shell"}}

    def test_crlf_file(self, write_module, install_distribution):
        install_distribution("fakepkg", "1.0")
        path = write_module('''
            # /// script
            # dependencies = ["fakepkg"]
            # ///
        ''', newline="\r\n")
        assert ModuleWrapper(path).script_metadata.dependencies[0].name == "fakepkg"

    def test_invalid_metadata_names_file(self, write_module):
        path = write_module('''
            # /// script
            # dependencies = "not-a-list"
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match=str(path.name)):
            ModuleWrapper(path)

    def test_unsatisfied_dependency_blocks_execution(self, write_module, site_dir, tmp_path):
        marker = tmp_path / "executed"
        path = write_module(f'''
            # /// script
            # dependencies = ["modwrap-test-absent>=1", "modwrap-test-other"]
            # ///
            open({str(marker)!r}, "w").close()
        ''', name="blocked")

        with pytest.raises(UnsatisfiedRequirementsError) as excinfo:
            ModuleWrapper(path)

        error = excinfo.value
        assert not marker.exists()
        assert "blocked" not in sys.modules
        assert isinstance(error, ImportError)
        assert [str(p.requirement) for p in error.unsatisfied] == [
            "modwrap-test-absent>=1",
            "modwrap-test-other",
        ]
        assert error.requires_python is None
        assert error.path == str(path.resolve())
        assert error.name == "blocked"

    def test_version_conflict_blocks_execution(self, write_module, install_distribution):
        install_distribution("httpx", "0.28.1")
        path = write_module('''
            # /// script
            # dependencies = ["httpx==0.27"]
            # ///
        ''')
        with pytest.raises(UnsatisfiedRequirementsError, match="installed 0.28.1 does not satisfy ==0.27"):
            ModuleWrapper(path)

    def test_requires_python_blocks_execution(self, write_module):
        path = write_module('''
            # /// script
            # requires-python = "<3"
            # ///
        ''')
        with pytest.raises(UnsatisfiedRequirementsError) as excinfo:
            ModuleWrapper(path)

        assert str(excinfo.value.requires_python) == "<3"
        assert "requires-python <3 (running " in str(excinfo.value)

    def test_check_can_be_disabled(self, write_module, site_dir):
        path = write_module('''
            # /// script
            # requires-python = "<3"
            # dependencies = ["modwrap-test-absent"]
            # ///
            X = 1
        ''')
        wrapper = ModuleWrapper(path, check_requirements=False)

        assert wrapper.module.X == 1
        assert wrapper.get_dependencies()["unsatisfied"] == ["modwrap-test-absent"]

    def test_marker_not_applying_does_not_block(self, write_module, site_dir):
        path = write_module('''
            # /// script
            # dependencies = ["modwrap-test-absent; python_version < '3'"]
            # ///
            X = 1
        ''')
        assert ModuleWrapper(path).module.X == 1


class TestDependencies:
    """Static dependency analysis."""

    def test_classification(self, write_module, site_dir):
        (site_dir / "fake_third_party.py").write_text("", encoding="utf-8")
        path = write_module('''
            import os.path
            import json, sys
            from collections import abc
            import fake_third_party

            try:
                import modwrap_test_missing_module
            except ImportError:
                pass

            def later():
                from . import sibling_relative
                from modwrap_test_missing_nested.sub import thing
        ''', name="classify")

        deps = ModuleWrapper(path).get_dependencies()

        assert deps["stdlib"] == ["collections", "json", "os", "sys"]
        assert deps["third_party"] == ["fake_third_party"]
        assert deps["missing"] == ["modwrap_test_missing_module", "modwrap_test_missing_nested"]
        assert deps["declared"] == []
        assert deps["unsatisfied"] == []

    def test_sibling_modules_follow_sys_path(self, write_module, tmp_path, monkeypatch):
        # The report must match what loading does: siblings are missing while
        # their directory is not on sys.path, and found once it is.
        modules_dir = tmp_path / "modules"
        modules_dir.mkdir(exist_ok=True)
        (modules_dir / "local_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
        (modules_dir / "local_pkg").mkdir()
        (modules_dir / "local_pkg" / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")
        (modules_dir / "local_ns").mkdir()
        (modules_dir / "local_ns" / "part.py").write_text("VALUE = 3\n", encoding="utf-8")
        path = write_module('''
            import local_helper
            import local_pkg
            import local_ns.part
            TOTAL = local_helper.VALUE + local_pkg.VALUE + local_ns.part.VALUE
        ''', directory=modules_dir)
        names = ["local_helper", "local_ns", "local_pkg"]

        wrapper = ModuleWrapper(path, load=False)
        assert wrapper.get_dependencies()["missing"] == names
        with pytest.raises(MissingImportsError) as excinfo:
            wrapper.load()
        assert excinfo.value.siblings == tuple(names)

        monkeypatch.syspath_prepend(str(modules_dir))

        deps = wrapper.get_dependencies()
        assert deps["missing"] == []
        assert deps["third_party"] == names
        assert wrapper.load().TOTAL == 6

    def test_does_not_import_discovered_modules(self, write_module, site_dir, tmp_path):
        marker = tmp_path / "imported"
        (site_dir / "side_effect_pkg.py").write_text(
            f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
        )
        path = write_module('''
            def lazy():
                import side_effect_pkg
        ''')

        deps = ModuleWrapper(path).get_dependencies()

        assert deps["third_party"] == ["side_effect_pkg"]
        assert not marker.exists()
        assert "side_effect_pkg" not in sys.modules

    def test_builtin_modules_are_stdlib(self, write_module):
        path = write_module("import builtins, _io, __future__\n")
        assert ModuleWrapper(path).get_dependencies()["stdlib"] == ["__future__", "_io", "builtins"]

    def test_declared_and_unsatisfied(self, write_module, install_distribution):
        # Names are fake so the result does not depend on what the machine
        # running the tests has installed.
        install_distribution("modwrap-test-yaml", "6.0.1")
        path = write_module('''
            # /// script
            # dependencies = [
            #   "modwrap-test-yaml>=6",
            #   "modwrap-test-cv>=4",
            #   "modwrap-test-http[socks]",
            # ]
            # ///
            try:
                import modwrap_test_yaml_mod, modwrap_test_cv_mod
            except ImportError:
                pass
        ''')
        deps = ModuleWrapper(path, check_requirements=False).get_dependencies()

        assert deps["declared"] == [
            "modwrap-test-yaml>=6",
            "modwrap-test-cv>=4",
            "modwrap-test-http[socks]",
        ]
        assert deps["unsatisfied"] == ["modwrap-test-cv>=4", "modwrap-test-http[socks]"]
        assert deps["missing"] == ["modwrap_test_cv_mod", "modwrap_test_yaml_mod"]

    def test_platform_specific_stdlib_module_is_missing_when_unavailable(self, write_module):
        unavailable = "fcntl" if sys.platform == "win32" else "winreg"
        path = write_module(f"def later():\n    import {unavailable}\n")

        deps = ModuleWrapper(path).get_dependencies()

        assert deps["missing"] == [unavailable]
        assert deps["stdlib"] == []


class TestDeferredLoading:
    """Inspecting a module with load=False, then loading it."""

    def test_load_false_does_not_execute(self, write_module, tmp_path):
        marker = tmp_path / "executed"
        path = write_module(f"open({str(marker)!r}, 'w').close()\n", name="deferred")

        wrapper = ModuleWrapper(path, load=False)

        assert not wrapper.loaded
        assert not marker.exists()
        assert "deferred" not in sys.modules

        module = wrapper.load()

        assert wrapper.loaded
        assert marker.exists()
        assert sys.modules["deferred"] is module
        assert wrapper.load() is module
        assert wrapper.module is module

    def test_dependencies_of_module_that_cannot_load(self, write_module):
        path = write_module('''
            import json
            import modwrap_test_missing_a
            import modwrap_test_missing_b
        ''')

        wrapper = ModuleWrapper(path, load=False)
        deps = wrapper.get_dependencies()

        assert deps["stdlib"] == ["json"]
        assert deps["missing"] == ["modwrap_test_missing_a", "modwrap_test_missing_b"]
        with pytest.raises(MissingImportsError):
            wrapper.load()
        assert not wrapper.loaded

    def test_dependencies_of_module_with_unsatisfied_requirements(self, write_module, site_dir, tmp_path):
        marker = tmp_path / "executed"
        path = write_module(f'''
            # /// script
            # dependencies = ["modwrap-test-absent"]
            # ///
            open({str(marker)!r}, "w").close()
        ''')

        wrapper = ModuleWrapper(path, load=False)

        assert wrapper.get_dependencies()["unsatisfied"] == ["modwrap-test-absent"]
        with pytest.raises(UnsatisfiedRequirementsError):
            wrapper.load()
        assert not marker.exists()

    def test_access_loads_on_demand(self, write_module):
        wrapper = ModuleWrapper(write_module("def f():\n    return 1\n"), load=False)

        assert wrapper.get_callable("f")() == 1
        assert wrapper.loaded

    def test_load_can_be_retried(self, write_module, site_dir):
        path = write_module("import modwrap_test_late\nX = modwrap_test_late.VALUE\n")
        wrapper = ModuleWrapper(path, load=False)

        with pytest.raises(MissingImportsError):
            wrapper.load()

        (site_dir / "modwrap_test_late.py").write_text("VALUE = 7\n", encoding="utf-8")
        __import__("importlib").invalidate_caches()

        assert wrapper.load().X == 7

    def test_metadata_errors_are_raised_even_without_loading(self, write_module):
        path = write_module("# /// script\n# dependencies = 1\n# ///\n")
        with pytest.raises(ScriptMetadataError):
            ModuleWrapper(path, load=False)


class TestMissingImports:
    """Reporting every missing import when execution fails on one."""

    def test_lists_every_missing_import(self, write_module):
        path = write_module('''
            import json
            import modwrap_test_missing_b

            try:
                import modwrap_test_missing_a
            except ImportError:
                pass

            def later():
                from modwrap_test_missing_c.sub import thing
        ''', name="needs_many")

        with pytest.raises(MissingImportsError) as excinfo:
            ModuleWrapper(path)

        error = excinfo.value
        assert error.missing == (
            "modwrap_test_missing_a",
            "modwrap_test_missing_b",
            "modwrap_test_missing_c",
        )
        assert error.name == "modwrap_test_missing_b"
        assert error.path == str(path.resolve())
        assert isinstance(error, ModuleNotFoundError)
        assert isinstance(error.__cause__, ModuleNotFoundError)
        assert "needs_many" not in sys.modules
        assert "modwrap_test_missing_a, modwrap_test_missing_b, modwrap_test_missing_c" in str(error)
        assert "(failed on 'modwrap_test_missing_b')" in str(error)

    def test_sibling_hint(self, write_module, tmp_path):
        modules_dir = tmp_path / "modules"
        modules_dir.mkdir(exist_ok=True)
        (modules_dir / "local_helper.py").write_text("", encoding="utf-8")

        with pytest.raises(MissingImportsError) as excinfo:
            ModuleWrapper(write_module("import local_helper\n", directory=modules_dir))

        error = excinfo.value
        assert error.siblings == ("local_helper",)
        assert "Found next to the module: local_helper. Its directory is not on sys.path" in str(error)
        assert "PEP 723" not in str(error)

    def test_sibling_and_distribution_hints_together(self, write_module, tmp_path):
        modules_dir = tmp_path / "modules"
        modules_dir.mkdir(exist_ok=True)
        (modules_dir / "local_helper.py").write_text("", encoding="utf-8")

        with pytest.raises(MissingImportsError) as excinfo:
            ModuleWrapper(write_module("import local_helper\nimport modwrap_test_missing\n", directory=modules_dir))

        error = excinfo.value
        assert error.missing == ("local_helper", "modwrap_test_missing")
        assert error.siblings == ("local_helper",)
        assert "Found next to the module: local_helper." in str(error)
        assert "PEP 723" in str(error)

    def test_no_sibling_hint_when_none_exist(self, write_module):
        with pytest.raises(MissingImportsError) as excinfo:
            ModuleWrapper(write_module("import modwrap_test_missing\n"))
        assert excinfo.value.siblings == ()
        assert "Found next to the module" not in str(excinfo.value)

    def test_hint_without_script_block(self, write_module):
        with pytest.raises(MissingImportsError, match="in a PEP 723 '# /// script' block"):
            ModuleWrapper(write_module("import modwrap_test_missing\n"))

    def test_hint_with_script_block(self, write_module):
        path = write_module('''
            # /// script
            # dependencies = []
            # ///
            import modwrap_test_missing
        ''')
        with pytest.raises(MissingImportsError, match="in its '# /// script' block"):
            ModuleWrapper(path)

    def test_missing_submodule_of_missing_package(self, write_module):
        with pytest.raises(MissingImportsError) as excinfo:
            ModuleWrapper(write_module("import modwrap_test_pkg.sub\n"))
        assert excinfo.value.missing == ("modwrap_test_pkg",)

    def test_missing_submodule_of_found_package_is_unchanged(self, write_module):
        with pytest.raises(ModuleNotFoundError) as excinfo:
            ModuleWrapper(write_module("import json.modwrap_test_nope\n"))
        assert type(excinfo.value) is ModuleNotFoundError

    def test_broken_installed_package_is_unchanged(self, write_module, site_dir):
        # The failing import belongs to an installed package's own
        # dependencies, not to the module: the original error is accurate.
        (site_dir / "modwrap_test_broken.py").write_text(
            "import modwrap_test_transitive\n", encoding="utf-8"
        )
        with pytest.raises(ModuleNotFoundError) as excinfo:
            ModuleWrapper(write_module("import modwrap_test_broken\n"))

        assert type(excinfo.value) is ModuleNotFoundError
        assert excinfo.value.name == "modwrap_test_transitive"

    def test_other_import_errors_are_unchanged(self, write_module):
        with pytest.raises(ImportError) as excinfo:
            ModuleWrapper(write_module("from json import modwrap_test_nope\n"))
        assert type(excinfo.value) is ImportError
