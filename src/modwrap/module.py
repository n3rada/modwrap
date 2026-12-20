# modwrap/module.py

"""Deterministic dynamic loader for Python source files.

This module provides ModuleWrapper, which reads a Python source file once,
validates its syntax and its inline script metadata (PEP 723), checks the
requirements that metadata declares, and only then executes the module. It
also exposes reflection helpers over the loaded module.

Loaded modules are trusted local code, not sandboxed extensions: loading
executes the module's top-level code in the current interpreter.
"""

from __future__ import annotations

import ast
import inspect
import sys
import tokenize
from collections.abc import Callable
from importlib.machinery import PathFinder
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import get_type_hints

from .metadata import (
    ScriptMetadata,
    ScriptMetadataError,
    UnsatisfiedRequirementsError,
    read_script_metadata,
    running_python_version,
)

_STDLIB_NAMES = frozenset(sys.stdlib_module_names)


class MissingImportsError(ModuleNotFoundError):
    """Raised when a module fails to load because modules it imports cannot be found.

    Python stops at the first failed import; this error lists every import
    in the source that cannot be found, found by static analysis. Subclasses
    ModuleNotFoundError, so existing handlers keep working; the original
    error is chained as ``__cause__``.

    The names are import names (``yaml``), which may differ from the names
    of the distributions that provide them (``pyyaml``). For exact install
    specifiers, declare dependencies in a PEP 723 script block.

    Some missing names may exist as modules next to the source file. They
    still cannot be imported: loading a file through ModuleWrapper does not
    put its directory on ``sys.path``, unlike running it as a script. Those
    names are listed in ``siblings``.

    Attributes:
        missing: Every top-level module the source imports that cannot be
            found, sorted. Includes imports guarded by ``try``/``except`` or
            inside functions, which may be optional.
        siblings: The names in ``missing`` that exist as modules in the
            source file's directory, which is not on ``sys.path``.
        name: The module whose import failed, as reported by Python.
        path: Path of the module being loaded.
    """

    def __init__(
        self,
        module_path: str | Path,
        *,
        missing: list[str],
        failed: str,
        has_script_metadata: bool = False,
        siblings: list[str] | None = None,
    ) -> None:
        """Initialize the error and build its message.

        Args:
            module_path: Path of the module being loaded.
            missing: Top-level import names that cannot be found.
            failed: The module whose import failed.
            has_script_metadata: Whether the module already has a PEP 723
                script block, which tailors the hint in the message.
            siblings: Names in ``missing`` that exist as modules in the
                source file's directory.
        """
        self.missing = tuple(missing)
        self.siblings = tuple(siblings or ())

        lines = [
            f"{module_path} imports modules that cannot be found: {', '.join(missing)} "
            f"(failed on {failed!r})"
        ]
        if self.siblings:
            lines.append(
                f"Found next to the module: {', '.join(self.siblings)}. Its directory is "
                "not on sys.path; add it to sys.path, or import them through a package."
            )
        if set(self.missing) - set(self.siblings):
            where = "its" if has_script_metadata else "a PEP 723"
            lines.append(
                "These are import names, which may differ from the distribution names to "
                f"install. Declare dependencies in {where} '# /// script' block to get "
                "exact install specifiers."
            )
        super().__init__("\n".join(lines), name=failed, path=str(module_path))


class ModuleWrapper:
    """Dynamic Python module loader with introspection utilities.

    The source file is read exactly once during initialization, validated,
    cached in memory, and reused for all subsequent operations.

    Inspection and execution are separate steps. With ``load=False`` the
    module is read and analysed but not executed, so its dependencies can
    be inspected even when it could not be loaded; it is executed by
    load(), or on first access to anything that needs the module object.

    Example:
        >>> wrapper = ModuleWrapper("plugins/shell.py")
        >>> wrapper.get_callable("execute")(command="whoami")

        Inspecting before executing:

        >>> wrapper = ModuleWrapper("plugins/vision.py", load=False)
        >>> deps = wrapper.get_dependencies()
        >>> if not deps["missing"] and not deps["unsatisfied"]:
        ...     wrapper.load()

    Attributes:
        MAX_BYTES: Maximum file size in bytes accepted unless
            ``allow_large_file`` is set.
    """

    MAX_BYTES: int = 1_000_000

    def __init__(
        self,
        module_path: str | Path,
        allow_large_file: bool = False,
        check_requirements: bool = True,
        load: bool = True,
    ) -> None:
        """Read and validate a Python source file, then load it unless told not to.

        Steps run in this order:

        1. Read the source, honouring its PEP 263 encoding declaration.
        2. Check that it is valid Python syntax.
        3. Read its inline script metadata (PEP 723), if any.
        4. If ``load`` is set, run load(): check the declared requirements,
           then execute the module.

        Steps 1 to 3 never execute the module's code.

        Args:
            module_path: Path to the Python source file.
            allow_large_file: Whether to accept files larger than MAX_BYTES.
            check_requirements: Whether load() refuses to execute the module
                when the requirements declared in its script metadata are
                not satisfied.
            load: Whether to load the module now. If False, it is loaded by
                load() or on first access to the module object.

        Raises:
            TypeError: If module_path is not a string or Path.
            FileNotFoundError: If the file does not exist.
            IsADirectoryError: If the path is not a file.
            ValueError: If the file is too large, cannot be decoded, or is
                not valid Python syntax.
            ScriptMetadataError: If the script metadata block is invalid.
                Subclass of ValueError.
            UnsatisfiedRequirementsError: If ``load`` is set; see load().
            MissingImportsError: If ``load`` is set; see load().
            Exception: If ``load`` is set, any exception raised by the
                module's top-level code.
        """
        if not isinstance(module_path, (str, Path)):
            raise TypeError("module_path must be a string or Path")

        self._path: Path = Path(module_path).expanduser().resolve(strict=True)

        if not self._path.is_file():
            raise IsADirectoryError(f"Not a file: {self._path}")

        if not allow_large_file and self._path.stat().st_size > self.MAX_BYTES:
            raise ValueError(f"File too large: {self._path}")

        self._source: str = self._read_source()
        self._tree: ast.Module = self._parse_source()
        self._metadata: ScriptMetadata | None = self._read_metadata()

        self._name: str = self._path.stem
        self._check_requirements: bool = check_requirements
        self._module: ModuleType | None = None

        if load:
            self.load()

    def __repr__(self) -> str:
        return f"ModuleWrapper(path={self._path!s}, name={self._name!r})"

    def __str__(self) -> str:
        return str(self._path)

    def load(self) -> ModuleType:
        """Execute the module, if it has not been executed yet.

        If ``check_requirements`` was set, the requirements declared in the
        script metadata are checked first, and the module's code is not
        executed when they are unmet. Calling load() again after a success
        returns the same module; after a failure, it tries again.

        Returns:
            The loaded module.

        Raises:
            UnsatisfiedRequirementsError: If ``check_requirements`` is set
                and the declared requirements are not satisfied. Subclass of
                ImportError.
            MissingImportsError: If the module fails to import a module that
                the source imports itself and that cannot be found. Lists
                every such import, not just the first. Subclass of
                ModuleNotFoundError.
            ImportError: If no import spec can be built for the file.
            Exception: Any other exception raised by the module's top-level
                code, unchanged.
        """
        if self._module is None:
            if self._check_requirements:
                self._verify_requirements()
            self._module = self._load_module()
        return self._module

    @property
    def loaded(self) -> bool:
        """Whether the module has been executed."""
        return self._module is not None

    @property
    def module(self) -> ModuleType:
        """The module object, loaded on first access if needed.

        Raises:
            Exception: Anything load() raises, if the module was not loaded.
        """
        return self.load()

    @property
    def path(self) -> Path:
        """Absolute, resolved path of the source file."""
        return self._path

    @property
    def name(self) -> str:
        """File name of the module, without its suffix."""
        return self._name

    @property
    def source(self) -> str:
        """Cached Python source code."""
        return self._source

    @property
    def script_metadata(self) -> ScriptMetadata | None:
        """Inline script metadata (PEP 723), or None if the file has none."""
        return self._metadata

    def get_callable(self, name: str) -> Callable:
        """Retrieve a callable by name.

        Args:
            name: Function name, or ``Class.method`` for a method.

        Returns:
            The callable object.

        Raises:
            AttributeError: If ``Class`` in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable.
        """
        return self._resolve_callable(name)

    def has_callable(self, name: str) -> bool:
        """Check whether a callable exists.

        Args:
            name: Function name, or ``Class.method`` for a method.

        Returns:
            True if the name resolves to a callable.
        """
        try:
            self._resolve_callable(name)
            return True
        except Exception:
            return False

    def validate_args(self, func_name: str, expected: list[str]) -> None:
        """Validate that a callable accepts the expected argument names.

        Args:
            func_name: Function name, or ``Class.method`` for a method.
            expected: Argument names that must be present.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable, or an
                expected argument is missing.
        """
        fn = self._resolve_callable(func_name)
        sig = inspect.signature(fn)
        names = {p.name for p in sig.parameters.values() if p.name != "self"}

        for arg in expected:
            if arg not in names:
                raise TypeError(f"Missing expected argument: {arg}")

    def has_args(self, func_name: str, expected: list[str]) -> bool:
        """Non-raising version of validate_args().

        Args:
            func_name: Function name, or ``Class.method`` for a method.
            expected: Argument names that must be present.

        Returns:
            True if the callable exists and accepts every expected argument.
        """
        try:
            self.validate_args(func_name, expected)
            return True
        except Exception:
            return False

    def validate_signature(
        self,
        func_name: str,
        expected: dict[str, type] | list[str | tuple[str, type]],
    ) -> None:
        """Validate a callable's parameters and their type annotations.

        Args:
            func_name: Function name, or ``Class.method`` for a method.
            expected: Either a mapping of parameter name to annotation, or a
                list whose items are a parameter name (presence only) or a
                ``(name, annotation)`` tuple.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable, a
                parameter is missing, an annotation differs, or expected is
                neither a dict nor a list.
        """
        fn = self._resolve_callable(func_name)
        sig = inspect.signature(fn)
        params = sig.parameters
        annotations = fn.__annotations__

        if isinstance(expected, dict):
            for name, typ in expected.items():
                if name not in params:
                    raise TypeError(f"Missing parameter: {name}")
                if annotations.get(name) != typ:
                    raise TypeError(
                        f"Bad type for {name}: expected {typ}, got {annotations.get(name)}"
                    )
        elif isinstance(expected, list):
            for item in expected:
                name, typ = item if isinstance(item, tuple) else (item, None)
                if name not in params:
                    raise TypeError(f"Missing parameter: {name}")
                if typ and annotations.get(name) != typ:
                    raise TypeError(
                        f"Bad type for {name}: expected {typ}, got {annotations.get(name)}"
                    )
        else:
            raise TypeError("expected must be dict or list")

    def has_signature(
        self,
        func_name: str,
        expected: dict[str, type] | list[str | tuple[str, type]],
    ) -> bool:
        """Non-raising version of validate_signature().

        Args:
            func_name: Function name, or ``Class.method`` for a method.
            expected: Expected parameters, as for validate_signature().

        Returns:
            True if the callable exists and matches the expected signature.
        """
        try:
            self.validate_signature(func_name, expected)
            return True
        except Exception:
            return False

    def get_class(
        self,
        name: str | None = None,
        must_inherit: type | None = None,
    ) -> type | None:
        """Retrieve a class defined in the module.

        Classes imported into the module from elsewhere are ignored.

        Args:
            name: Class name to match. Any name if None.
            must_inherit: Base class the class must be a subclass of.

        Returns:
            The first matching class in definition order, or None.
        """
        module = self.module
        for obj in module.__dict__.values():
            if not isinstance(obj, type):
                continue
            if obj.__module__ != module.__name__:
                continue
            if name and obj.__name__ != name:
                continue
            if must_inherit and not issubclass(obj, must_inherit):
                continue
            return obj
        return None

    def get_doc(self, func_name: str) -> str | None:
        """Return the full docstring of a callable.

        Args:
            func_name: Function name, or ``Class.method`` for a method.

        Returns:
            The cleaned docstring, or None if the callable has none.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable.
        """
        fn = self._resolve_callable(func_name)
        doc = inspect.getdoc(fn)
        return doc.strip() if doc else None

    def get_doc_summary(self, func_name: str) -> str | None:
        """Return the first line of a callable's docstring.

        Args:
            func_name: Function name, or ``Class.method`` for a method.

        Returns:
            The summary line, or None if the callable has no docstring.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable.
        """
        doc = self.get_doc(func_name)
        return doc.splitlines()[0] if doc else None

    def get_signature(self, func_path: str) -> dict[str, dict[str, object]]:
        """Extract a callable's signature as structured metadata.

        Args:
            func_path: Function name, or ``Class.method`` for a method.

        Returns:
            Mapping of parameter name to ``{"type": str, "default": object}``,
            where ``type`` is ``"Any"`` for unannotated parameters and
            ``default`` is None for parameters without a default.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable.
        """
        fn = self._resolve_callable(func_path)
        sig = inspect.signature(fn)
        hints = get_type_hints(fn)

        return {
            p.name: {
                "type": str(hints.get(p.name, "Any")),
                "default": (
                    None if p.default is inspect.Parameter.empty else p.default
                ),
            }
            for p in sig.parameters.values()
            if p.name != "self"
        }

    def get_dependencies(self) -> dict[str, list[str]]:
        """Analyze the module's dependencies.

        This never executes code: neither the module's (it works on a
        wrapper created with ``load=False``, including one whose module
        cannot be loaded) nor that of the modules it imports.

        Two sources are combined:

        * Imports found by static analysis of the source, wherever they
          appear (top level, functions, ``try`` blocks). These are import
          names (``yaml``), not distribution names (``pyyaml``), so a missing
          import name is only a hint about what to install. Relative imports
          are ignored. Imports are located with ``importlib.util.find_spec``,
          which finds modules without importing them, and identified as
          standard library with ``sys.stdlib_module_names``.
        * Requirements declared in the inline script metadata (PEP 723).
          These are authoritative distribution requirements with version
          specifiers, ready to pass to an installer.

        Returns:
            A mapping with these keys, each a sorted list except where noted:

            * ``stdlib``: imported standard library modules available on
              this interpreter.
            * ``third_party``: other imported modules that can be found.
            * ``missing``: imported modules that cannot be found, so loading
              the module would fail on them. Includes standard library
              modules unavailable on this platform or build (``winreg`` on
              Linux, ``tkinter`` without Tk), and modules next to the source
              file when its directory is not on ``sys.path``.
            * ``declared``: requirements declared in the script metadata, in
              declaration order.
            * ``unsatisfied``: declared requirements the running environment
              does not satisfy, in declaration order.
        """
        declared = list(self._metadata.dependencies) if self._metadata else []
        unsatisfied = self._metadata.unsatisfied_dependencies() if self._metadata else []

        return {
            **self._classify_imports(),
            "declared": [str(req) for req in declared],
            "unsatisfied": [str(problem.requirement) for problem in unsatisfied],
        }

    def _classify_imports(self) -> dict[str, list[str]]:
        """Classify the top-level modules the source imports, without importing them.

        Returns:
            Sorted lists of import names under ``stdlib``, ``third_party``
            and ``missing``. Relative imports are ignored.
        """
        imports = set()
        for node in ast.walk(self._tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imports.add(node.module.split(".", 1)[0])

        stdlib, third, missing = set(), set(), set()
        for name in imports:
            if name in sys.builtin_module_names:
                stdlib.add(name)
            elif not _is_findable(name):
                missing.add(name)
            elif name in _STDLIB_NAMES:
                stdlib.add(name)
            else:
                third.add(name)

        return {
            "stdlib": sorted(stdlib),
            "third_party": sorted(third),
            "missing": sorted(missing),
        }

    def _explain_missing_import(self, error: ModuleNotFoundError) -> MissingImportsError | None:
        """Turn a failed import of the module's own into a complete report.

        Args:
            error: The error raised while executing the module.

        Returns:
            An error listing every import of the module that cannot be found,
            or None if the module that failed to import is not one the
            source imports itself. That happens when an installed package
            is missing one of its own dependencies; the original error
            already describes that case accurately.
        """
        if not error.name:
            return None

        missing = self._classify_imports()["missing"]
        if error.name.split(".", 1)[0] not in missing:
            return None

        return MissingImportsError(
            self._path,
            missing=missing,
            failed=error.name,
            has_script_metadata=self._metadata is not None,
            siblings=self._find_siblings(missing),
        )

    def _find_siblings(self, names: list[str]) -> list[str]:
        """Find which names exist as modules in the source file's directory.

        Such modules cannot be imported unless that directory is on
        ``sys.path``: loading a file through ModuleWrapper does not add it,
        unlike running the file as a script. Nothing is imported.

        Args:
            names: Top-level import names to look for.

        Returns:
            The names, in the given order, that a path finder locates in the
            source file's directory: a ``.py`` file, a package, a namespace
            package directory, or a compiled module.
        """
        directory = [str(self._path.parent)]
        found = []
        for name in names:
            try:
                if PathFinder.find_spec(name, directory) is not None:
                    found.append(name)
            except (ImportError, ValueError):
                continue
        return found

    def _read_source(self) -> str:
        """Read the source file using PEP 263 compliant decoding.

        Returns:
            The source code, with universal newlines.

        Raises:
            ValueError: If the file cannot be decoded.
        """
        try:
            with tokenize.open(self._path) as f:
                return f.read()
        except (UnicodeDecodeError, SyntaxError) as exc:
            raise ValueError(f"Invalid Python source encoding in {self._path}") from exc

    def _parse_source(self) -> ast.Module:
        """Parse the cached source.

        Returns:
            The module's syntax tree.

        Raises:
            ValueError: If the source is not valid Python syntax.
        """
        try:
            return ast.parse(self._source, filename=str(self._path))
        except SyntaxError as exc:
            raise ValueError(f"Invalid Python syntax in {self._path}") from exc

    def _read_metadata(self) -> ScriptMetadata | None:
        """Read the inline script metadata of the cached source.

        Returns:
            The metadata, or None if the source has no ``script`` block.

        Raises:
            ScriptMetadataError: If the metadata block is invalid. The
                message names the file.
        """
        try:
            return read_script_metadata(self._source)
        except ScriptMetadataError as exc:
            raise ScriptMetadataError(f"{self._path}: {exc}") from exc

    def _verify_requirements(self) -> None:
        """Check the declared requirements against the running environment.

        Raises:
            UnsatisfiedRequirementsError: If ``requires-python`` excludes the
                running interpreter or a declared dependency is not
                satisfied.
        """
        if self._metadata is None:
            return

        python_version = running_python_version()
        python_ok = self._metadata.python_satisfied(python_version)
        unsatisfied = self._metadata.unsatisfied_dependencies()

        if python_ok and not unsatisfied:
            return

        raise UnsatisfiedRequirementsError(
            self._path,
            python_version=python_version,
            requires_python=None if python_ok else self._metadata.requires_python,
            unsatisfied=unsatisfied,
            module_name=self._name,
        )

    def _resolve_callable(self, name: str) -> Callable:
        """Resolve a function or ``Class.method`` name to a callable.

        Args:
            name: Function name, or ``Class.method`` for a method.

        Returns:
            The callable object.

        Raises:
            AttributeError: If the class in ``Class.method`` does not exist.
            TypeError: If the name does not resolve to a callable.
        """
        if "." in name:
            cls_name, fn_name = name.split(".", 1)
            cls = self.get_class(cls_name)
            if not cls:
                raise AttributeError(cls_name)
            fn = getattr(cls, fn_name, None)
        else:
            fn = getattr(self.module, name, None)

        if not callable(fn):
            raise TypeError(f"{name} is not callable")

        return fn

    def _load_module(self) -> ModuleType:
        """Execute the module and register it in ``sys.modules``.

        If execution fails, any entry the load added to ``sys.modules`` is
        removed again, so a failed load does not leave a half-initialized
        module behind.

        Returns:
            The executed module.

        Raises:
            ImportError: If no import spec can be built for the file.
            MissingImportsError: If the module's code fails to import a
                module that the source itself imports and that cannot be
                found. Lists every such import, not just the first.
            Exception: Any other exception raised by the module's top-level
                code, unchanged.
        """
        name = self._resolve_module_name()

        spec = spec_from_file_location(
            name,
            str(self._path),
            submodule_search_locations=None if "." not in name else [],
        )

        if not spec or not spec.loader:
            raise ImportError(f"Unable to load module: {name}")

        module = module_from_spec(spec)
        previous = sys.modules.get(name)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException as exc:
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
            if isinstance(exc, ModuleNotFoundError):
                explained = self._explain_missing_import(exc)
                if explained is not None:
                    raise explained from exc
            raise
        return module

    def _resolve_module_name(self) -> str:
        """Derive the module's dotted name from its project layout.

        Returns:
            The dotted path relative to the nearest project root's ``src``
            directory or the root itself, or the bare file stem when the file
            is not inside a project.
        """
        root = self._find_project_root()

        if not root:
            return self._path.stem

        for base in (root / "src", root):
            try:
                rel = self._path.relative_to(base).with_suffix("")
                return ".".join(rel.parts)
            except ValueError:
                continue

        return self._path.stem

    def _find_project_root(self) -> Path | None:
        """Find the nearest ancestor directory containing ``pyproject.toml``.

        Returns:
            The project root, or None if there is none.
        """
        p = self._path.parent
        while p != p.parent:
            if (p / "pyproject.toml").exists():
                return p
            p = p.parent
        return None


def _is_findable(name: str) -> bool:
    """Check whether a top-level module can be found, without importing it.

    Args:
        name: Top-level module name.

    Returns:
        True if an import system finder locates the module.
    """
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        return False
