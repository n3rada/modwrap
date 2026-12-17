# modwrap/metadata.py

"""Inline script metadata (PEP 723) for Python source files.

A source file can declare what it needs to run in a ``script`` metadata
block::

    # /// script
    # requires-python = ">=3.11"
    # dependencies = [
    #   "httpx>=0.28",
    #   "pyyaml",
    # ]
    # ///

Unlike import names discovered by static analysis, these are authored
distribution requirements (``pyyaml``, not ``yaml``) with exact version
specifiers, so they can be checked against the running environment and
reported as a copy-pasteable install command.

This module reads and validates the block according to the inline script
metadata specification, and checks it against the running interpreter and
its installed distributions. It never installs anything and never imports
the distributions it checks.

See Also:
    https://packaging.python.org/en/latest/specifications/inline-script-metadata/
"""

from __future__ import annotations

import io
import re
import sys
import tokenize
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

__all__ = [
    "METADATA_REGEX",
    "ScriptMetadata",
    "ScriptMetadataError",
    "UnsatisfiedRequirement",
    "UnsatisfiedRequirementsError",
    "read_script_metadata",
    "running_python_version",
]

METADATA_REGEX = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)*)^# ///$"
)
"""Regular expression for metadata blocks.

This is the specification's canonical expression with one change: the
content group repeats ``*`` instead of ``+``. The specification text, which
takes precedence over its regular expression, allows a block with no
content lines (a start line directly followed by ``# ///``), which the
canonical expression cannot match. Every other input matches identically.
"""

SCRIPT_TYPE = "script"
"""The only standardized block type, and the only one this module reads."""

_START_LINE = re.compile(r"^# /// (?P<type>[a-zA-Z0-9-]+)$")

_KNOWN_FIELDS = frozenset({"dependencies", "requires-python", "tool"})


class ScriptMetadataError(ValueError):
    """Raised when a ``script`` metadata block violates the specification."""


def running_python_version() -> str:
    """Return the running interpreter version as a PEP 440 version string.

    ``platform.python_version()`` is not used because development builds
    report values such as ``3.14.0a1+`` that are not valid PEP 440 versions.

    Returns:
        The version, e.g. ``"3.12.4"`` or ``"3.14.0rc1"``.
    """
    info = sys.version_info
    release = f"{info.major}.{info.minor}.{info.micro}"
    suffix = {"alpha": "a", "beta": "b", "candidate": "rc"}.get(info.releaselevel)
    return f"{release}{suffix}{info.serial}" if suffix else release


@dataclass(frozen=True)
class UnsatisfiedRequirement:
    """A declared dependency that the running environment does not satisfy.

    Attributes:
        requirement: The declared requirement.
        reason: Why the requirement is not satisfied, e.g. ``"not installed"``.
        installed: Installed version of the distribution, or None if absent.
    """

    requirement: Requirement
    reason: str
    installed: str | None = None

    def __str__(self) -> str:
        return f"{self.requirement}: {self.reason}"


@dataclass(frozen=True)
class ScriptMetadata:
    """Validated contents of a ``script`` metadata block.

    Attributes:
        dependencies: Declared runtime dependencies, in declaration order.
        requires_python: Declared compatible Python versions, or None if the
            field is absent.
        tool: The ``[tool]`` table, empty if absent. Same semantics as the
            ``[tool]`` table of ``pyproject.toml``.
        raw: The decoded TOML document, as written.
    """

    dependencies: tuple[Requirement, ...] = ()
    requires_python: SpecifierSet | None = None
    tool: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_table(cls, table: Mapping[str, Any]) -> ScriptMetadata:
        """Build metadata from a decoded ``script`` TOML table.

        Unknown top-level fields are kept in ``raw`` and otherwise ignored.

        Args:
            table: The decoded TOML document of a ``script`` block.

        Returns:
            The validated metadata.

        Raises:
            ScriptMetadataError: If ``dependencies`` is not a list of valid
                PEP 508 requirement strings, ``requires-python`` is not a
                valid PEP 440 version specifier, or ``tool`` is not a table.
        """
        dependencies = table.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ScriptMetadataError("'dependencies' must be an array of strings")

        requirements = []
        for entry in dependencies:
            if not isinstance(entry, str):
                raise ScriptMetadataError(
                    f"'dependencies' entries must be strings, got {entry!r}"
                )
            try:
                requirements.append(Requirement(entry))
            except InvalidRequirement as exc:
                raise ScriptMetadataError(
                    f"Invalid dependency {entry!r}: {exc}"
                ) from exc

        requires_python = None
        if "requires-python" in table:
            spec = table["requires-python"]
            if not isinstance(spec, str):
                raise ScriptMetadataError("'requires-python' must be a string")
            try:
                requires_python = SpecifierSet(spec)
            except InvalidSpecifier as exc:
                raise ScriptMetadataError(
                    f"Invalid 'requires-python' specifier {spec!r}: {exc}"
                ) from exc

        tool = table.get("tool", {})
        if not isinstance(tool, dict):
            raise ScriptMetadataError("'tool' must be a table")

        return cls(
            dependencies=tuple(requirements),
            requires_python=requires_python,
            tool=tool,
            raw=dict(table),
        )

    @property
    def unknown_fields(self) -> list[str]:
        """Top-level fields the specification does not define, sorted."""
        return sorted(set(self.raw) - _KNOWN_FIELDS)

    def python_satisfied(self, python_version: str | None = None) -> bool:
        """Check ``requires-python`` against a Python version.

        Pre-release interpreters are accepted when their version falls in the
        specified range, as installers do for ``requires-python``.

        Args:
            python_version: Version to check. Defaults to the running
                interpreter.

        Returns:
            True if ``requires-python`` is absent or contains the version.
        """
        if self.requires_python is None:
            return True
        version = python_version or running_python_version()
        return self.requires_python.contains(version, prereleases=True)

    def unsatisfied_dependencies(
        self,
        environment: Mapping[str, str] | None = None,
    ) -> list[UnsatisfiedRequirement]:
        """List declared dependencies the current environment does not satisfy.

        A dependency is unsatisfied if its distribution is not installed, if
        the installed version falls outside its specifier, or if a requested
        extra pulls in a dependency that is itself unsatisfied. Dependencies
        whose environment marker does not apply are skipped. Distributions
        are inspected through their installed metadata only: nothing is
        imported.

        Args:
            environment: PEP 508 marker variables that override the running
                environment's, e.g. ``{"sys_platform": "linux"}``.

        Returns:
            Unsatisfied dependencies, in declaration order.
        """
        env = dict(environment or {})
        problems = []
        for requirement in self.dependencies:
            problem = _check_requirement(requirement, env, seen=set())
            if problem is not None:
                problems.append(problem)
        return problems


class UnsatisfiedRequirementsError(ImportError):
    """Raised when a module declares requirements the environment does not meet.

    Subclasses ImportError so that callers which already handle failed
    imports keep working.

    Attributes:
        requires_python: The ``requires-python`` specifier, if the running
            interpreter does not satisfy it; otherwise None.
        python_version: The interpreter version that was checked.
        unsatisfied: Declared dependencies that are not satisfied.
    """

    def __init__(
        self,
        module_path: str | Path,
        *,
        python_version: str,
        requires_python: SpecifierSet | None = None,
        unsatisfied: tuple[UnsatisfiedRequirement, ...] | list[UnsatisfiedRequirement] = (),
        module_name: str | None = None,
    ) -> None:
        """Initialize the error and build its message.

        Args:
            module_path: Path of the module that declared the requirements.
            python_version: The interpreter version that was checked.
            requires_python: The unmet ``requires-python`` specifier, if any.
            unsatisfied: Unsatisfied declared dependencies.
            module_name: Name the module would have been loaded under.
        """
        self.requires_python = requires_python
        self.python_version = python_version
        self.unsatisfied = tuple(unsatisfied)

        lines = [f"{module_path} declares requirements the running environment does not satisfy:"]
        if requires_python is not None:
            lines.append(f"  requires-python {requires_python} (running {python_version})")
        lines.extend(f"  {problem}" for problem in self.unsatisfied)

        super().__init__("\n".join(lines), name=module_name, path=str(module_path))


def read_script_metadata(source: str) -> ScriptMetadata | None:
    """Read the ``script`` metadata block from Python source code.

    Only ``script`` blocks are decoded: blocks of other types are never read,
    as the specification requires. A block without its closing ``# ///``
    line is ignored. Only comment lines can form a block: text inside a
    string literal, such as a docstring showing an example block, is
    ignored. If the source cannot be tokenized as Python, it is scanned as
    plain text instead.

    Args:
        source: Python source code. Any of ``\\n``, ``\\r\\n`` and ``\\r`` line
            endings is accepted.

    Returns:
        The validated metadata, or None if the source has no ``script`` block.

    Raises:
        ScriptMetadataError: If there is more than one ``script`` block, a
            ``# /// script`` start line is nested inside a block, the block
            is not valid TOML, or its fields are invalid.
    """
    contents = [content for kind, content in _iter_blocks(source) if kind == SCRIPT_TYPE]

    if len(contents) > 1:
        raise ScriptMetadataError(f"Multiple '{SCRIPT_TYPE}' metadata blocks found")
    if not contents:
        return None

    try:
        table = tomllib.loads(contents[0])
    except tomllib.TOMLDecodeError as exc:
        raise ScriptMetadataError(
            f"Invalid TOML in '{SCRIPT_TYPE}' metadata block: {exc}"
        ) from exc

    return ScriptMetadata.from_table(table)


def _iter_blocks(source: str) -> Iterator[tuple[str, str]]:
    """Yield the type and decoded content of every closed metadata block.

    Args:
        source: Python source code.

    Yields:
        ``(type, content)`` pairs, where content has the comment prefix of
        each line removed.

    Raises:
        ScriptMetadataError: If a ``# /// script`` start line is nested in a
            block. The specification forbids nested start lines and lets
            tools reject them. A nested ``script`` start line means a
            duplicate or unclosed ``script`` block, which must not be
            silently merged into another block. Other nested start lines
            are accepted: the specification's own example of a valid block
            contains ``# /// text`` inside a multi-line TOML string.
    """
    text = _comment_lines_only(source.replace("\r\n", "\n").replace("\r", "\n"))

    for match in METADATA_REGEX.finditer(text):
        kind = match.group("type")
        lines = match.group("content").splitlines(keepends=True)

        for line in lines:
            nested = _START_LINE.match(line.rstrip("\n"))
            if nested and nested.group("type") == SCRIPT_TYPE:
                raise ScriptMetadataError(
                    f"'# /// {SCRIPT_TYPE}' start line nested inside a '{kind}' "
                    "block; is a closing '# ///' missing?"
                )

        yield kind, "".join(line[2:] if line.startswith("# ") else line[1:] for line in lines)


def _comment_lines_only(text: str) -> str:
    """Blank every line that is not a comment starting in column 0.

    The specification defines metadata blocks as comment blocks, but its
    regular expression also matches text inside string literals, such as a
    docstring documenting the block format. Blanking non-comment lines keeps
    line structure (a blank line ends a block like any non-comment line)
    while hiding string contents from the regular expression.

    Args:
        text: Source code with ``\\n`` line endings.

    Returns:
        The text with non-comment lines emptied, or the text unchanged if it
        cannot be tokenized as Python.
    """
    try:
        comment_rows = {
            token.start[0]
            for token in tokenize.generate_tokens(io.StringIO(text).readline)
            if token.type == tokenize.COMMENT and token.start[1] == 0
        }
    except (tokenize.TokenError, SyntaxError):
        return text

    return "\n".join(
        line if row in comment_rows else ""
        for row, line in enumerate(text.split("\n"), start=1)
    )


def _check_requirement(
    requirement: Requirement,
    environment: dict[str, str],
    seen: set[tuple[str, str]],
    *,
    evaluate_marker: bool = True,
) -> UnsatisfiedRequirement | None:
    """Check a single requirement against installed distributions.

    Args:
        requirement: The requirement to check.
        environment: PEP 508 marker variable overrides.
        seen: ``(distribution, extra)`` pairs already expanded, to stop
            cycles between extras.
        evaluate_marker: Whether to skip the requirement when its marker
            does not apply. False for requirements pulled in by an extra,
            whose marker was already evaluated with that extra.

    Returns:
        The problem, or None if the requirement is satisfied or does not
        apply.
    """
    if evaluate_marker and requirement.marker is not None:
        if not requirement.marker.evaluate({**environment, "extra": ""}):
            return None

    try:
        distribution = importlib_metadata.distribution(requirement.name)
    except importlib_metadata.PackageNotFoundError:
        return UnsatisfiedRequirement(requirement, "not installed")

    installed = distribution.version
    if requirement.specifier:
        # Parsed explicitly: depending on the packaging version, contains()
        # either raises on an invalid version or silently returns False.
        try:
            version = Version(installed)
        except InvalidVersion:
            return UnsatisfiedRequirement(
                requirement,
                f"installed version {installed!r} is not a valid version, "
                f"so it cannot be checked against {requirement.specifier}",
                installed,
            )
        if not requirement.specifier.contains(version, prereleases=True):
            return UnsatisfiedRequirement(
                requirement,
                f"installed {installed} does not satisfy {requirement.specifier}",
                installed,
            )

    for extra in sorted(requirement.extras):
        key = (canonicalize_name(requirement.name), canonicalize_name(extra))
        if key in seen:
            continue
        seen.add(key)

        for dependency in _extra_dependencies(distribution, extra, environment):
            problem = _check_requirement(
                dependency, environment, seen, evaluate_marker=False
            )
            if problem is not None:
                return UnsatisfiedRequirement(
                    requirement,
                    f"extra '{extra}' needs {_describe(dependency)} ({problem.reason})",
                    installed,
                )

    return None


def _describe(requirement: Requirement) -> str:
    """Format a requirement without its marker, for messages.

    Args:
        requirement: The requirement.

    Returns:
        Name, extras and specifier, e.g. ``"httpx[socks]>=0.28"``.
    """
    extras = f"[{','.join(sorted(requirement.extras))}]" if requirement.extras else ""
    return f"{requirement.name}{extras}{requirement.specifier}"


def _extra_dependencies(
    distribution: importlib_metadata.Distribution,
    extra: str,
    environment: dict[str, str],
) -> Iterator[Requirement]:
    """Yield the dependencies a distribution adds when an extra is requested.

    Dependencies that apply without the extra are not yielded: the installer
    already provided them along with the distribution.

    Args:
        distribution: Installed distribution.
        extra: Requested extra name.
        environment: PEP 508 marker variable overrides.

    Yields:
        Requirements gated on the extra. Unparseable ``Requires-Dist``
        entries are skipped.
    """
    extra = canonicalize_name(extra)
    for entry in distribution.requires or ():
        try:
            dependency = Requirement(entry)
        except InvalidRequirement:
            continue
        if dependency.marker is None:
            continue
        with_extra = dependency.marker.evaluate({**environment, "extra": extra})
        without_extra = dependency.marker.evaluate({**environment, "extra": ""})
        if with_extra and not without_extra:
            yield dependency
