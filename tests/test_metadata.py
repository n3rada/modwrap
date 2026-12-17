"""Tests for modwrap.metadata: reading and checking PEP 723 script metadata."""

from __future__ import annotations

import sys
import textwrap
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from modwrap import metadata
from modwrap.metadata import (
    ScriptMetadata,
    ScriptMetadataError,
    UnsatisfiedRequirement,
    UnsatisfiedRequirementsError,
    read_script_metadata,
    running_python_version,
)


def src(text: str) -> str:
    """Dedent a source snippet and drop its leading newline.

    Args:
        text: Indented triple-quoted source.

    Returns:
        The source as it would appear in a file.
    """
    return textwrap.dedent(text).lstrip("\n")


class TestReadBlock:
    """Block detection and content extraction, per the specification text."""

    def test_no_block(self):
        assert read_script_metadata("import os\n") is None

    def test_empty_source(self):
        assert read_script_metadata("") is None

    def test_specification_example(self):
        meta = read_script_metadata(src('''
            # /// script
            # requires-python = ">=3.11"
            # dependencies = [
            #   "requests<3",
            #   "rich",
            # ]
            # ///

            import requests
        '''))

        assert meta is not None
        assert [str(r) for r in meta.dependencies] == ["requests<3", "rich"]
        assert meta.requires_python == SpecifierSet(">=3.11")
        assert meta.tool == {}

    def test_empty_block(self):
        # Allowed by the specification text, though the canonical regex
        # requires at least one content line; the text takes precedence.
        assert read_script_metadata("# /// script\n# ///\n") == ScriptMetadata()

    def test_comment_after_closing_line_does_not_reopen_block(self):
        # Follows the reference implementation: the block closes at the last
        # '# ///' of a run of comment lines.
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = ["rich"]
            # ///
            # A regular comment.
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_adjacent_block_without_separator_errors(self):
        # With no line between them, the next block's lines become content
        # of the script block, which is then not valid TOML.
        text = src('''
            # /// script
            # dependencies = ["rich"]
            # ///
            # /// other
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match="Invalid TOML"):
            read_script_metadata(text)

    def test_unclosed_script_block_before_another_script_block_errors(self):
        text = src('''
            # /// script
            # dependencies = ["a"]
            # /// script
            # dependencies = ["b"]
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match="nested"):
            read_script_metadata(text)

    def test_adjacent_blocks_separated_by_blank_line(self):
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = ["rich"]
            # ///

            # /// other
            # ///
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_block_with_only_blank_comment_line(self):
        meta = read_script_metadata("# /// script\n#\n# ///\n")
        assert meta == ScriptMetadata()

    def test_bare_hash_lines_are_empty_content_lines(self):
        meta = read_script_metadata(src('''
            # /// script
            #
            # dependencies = ["rich"]
            #
            # ///
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_closing_line_at_end_of_file_without_newline(self):
        meta = read_script_metadata('# /// script\n# dependencies = ["rich"]\n# ///')
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_block_after_code_and_docstring(self):
        meta = read_script_metadata(src('''
            """Module docstring."""
            import os

            # /// script
            # dependencies = ["rich"]
            # ///
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    @pytest.mark.parametrize("newline", ["\r\n", "\r"])
    def test_non_lf_line_endings(self, newline):
        text = '# /// script\n# dependencies = ["rich"]\n# ///\n'.replace("\n", newline)
        meta = read_script_metadata(text)
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_unclosed_block_is_ignored(self):
        assert read_script_metadata('# /// script\n# dependencies = ["rich"]\n\nimport os\n') is None

    def test_unclosed_block_before_valid_block_is_ignored(self):
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = ["ignored"]

            import os

            # /// script
            # dependencies = ["rich"]
            # ///
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_content_line_without_space_invalidates_block(self):
        # '#x' is not a valid content line, so there is no closed block.
        assert read_script_metadata('# /// script\n#dependencies = ["rich"]\n# ///\n') is None

    def test_tab_after_hash_invalidates_block(self):
        assert read_script_metadata('# /// script\n#\tdependencies = ["rich"]\n# ///\n') is None

    @pytest.mark.parametrize(
        "start",
        ["#/// script", "# ///script", "#  /// script", " # /// script", "# /// script ", "# //// script"],
    )
    def test_malformed_start_line_is_not_a_block(self, start):
        assert read_script_metadata(f'{start}\n# dependencies = ["rich"]\n# ///\n') is None

    @pytest.mark.parametrize("end", ["# /// ", "#///", " # ///", "# ////"])
    def test_malformed_end_line_does_not_close(self, end):
        assert read_script_metadata(f'# /// script\n# dependencies = ["rich"]\n{end}\n\n') is None

    def test_embedded_end_markers_inside_toml_string(self):
        # From the specification: the last '# ///' followed by a line that is
        # not a content line closes the block.
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = ["rich"]
            # [tool.example]
            # embedded-csharp = """
            # /// <summary>
            # /// text
            # ///
            # /// </summary>
            # public class MyClass { }
            # """
            # ///

            import rich
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]
        assert "/// <summary>" in meta.tool["example"]["embedded-csharp"]

    def test_multiple_script_blocks_error(self):
        text = src('''
            # /// script
            # dependencies = ["a"]
            # ///

            # /// script
            # dependencies = ["b"]
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match="Multiple 'script'"):
            read_script_metadata(text)

    def test_other_block_types_are_not_read(self):
        meta = read_script_metadata(src('''
            # /// other-tool
            # this is { not toml
            # ///

            # /// script
            # dependencies = ["rich"]
            # ///
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_only_other_block_types(self):
        assert read_script_metadata("# /// pyproject\n# [run]\n# ///\n") is None

    def test_unclosed_script_block_swallowing_next_block_errors(self):
        text = src('''
            # /// script
            # dependencies = ["a"]
            # /// other
            # key = 1
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match="Invalid TOML"):
            read_script_metadata(text)

    def test_nested_non_script_start_line_in_toml_string_is_valid(self):
        meta = read_script_metadata(src('''
            # /// script
            # [tool.example]
            # text = """
            # /// other
            # """
            # ///
        '''))
        assert meta.tool["example"]["text"] == "/// other\n"

    def test_script_start_nested_in_other_block_errors(self):
        text = src('''
            # /// other
            # /// script
            # dependencies = ["a"]
            # ///
        ''')
        with pytest.raises(ScriptMetadataError, match="nested"):
            read_script_metadata(text)

    def test_nesting_between_non_script_blocks_is_not_our_concern(self):
        text = src('''
            # /// one
            # /// two
            # ///
        ''')
        assert read_script_metadata(text) is None

    def test_block_inside_docstring_is_ignored(self):
        text = src('''
            """Plugins declare requirements like this:

            # /// script
            # dependencies = ["documented-only"]
            # ///
            """
        ''')
        assert read_script_metadata(text) is None

    def test_malformed_block_inside_string_is_ignored(self):
        text = src('''
            EXAMPLE = """
            # /// script
            # dependencies = "not a list"
            # ///
            """
        ''')
        assert read_script_metadata(text) is None

    def test_real_block_next_to_docstring_example(self):
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = ["rich"]
            # ///
            """Example:

            # /// script
            # dependencies = ["documented-only"]
            # ///
            """
        '''))
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_indented_comment_block_is_ignored(self):
        text = src('''
            def f():
                # /// script
                # dependencies = ["rich"]
                # ///
                pass
        ''')
        assert read_script_metadata(text) is None

    def test_untokenizable_text_is_scanned_as_plain_text(self):
        text = '# /// script\n# dependencies = ["rich"]\n# ///\n"""unterminated\n'
        meta = read_script_metadata(text)
        assert [str(r) for r in meta.dependencies] == ["rich"]

    def test_invalid_toml(self):
        with pytest.raises(ScriptMetadataError, match="Invalid TOML"):
            read_script_metadata("# /// script\n# dependencies = [\n# ///\n")

    def test_error_is_a_value_error(self):
        assert issubclass(ScriptMetadataError, ValueError)


class TestFields:
    """Validation of the ``script`` table's fields."""

    def test_dependencies_must_be_array(self):
        with pytest.raises(ScriptMetadataError, match="array"):
            read_script_metadata('# /// script\n# dependencies = "rich"\n# ///\n')

    def test_dependency_entries_must_be_strings(self):
        with pytest.raises(ScriptMetadataError, match="strings"):
            read_script_metadata("# /// script\n# dependencies = [1]\n# ///\n")

    @pytest.mark.parametrize("entry", ["not a requirement!", "rich >= ", "rich; os_name =="])
    def test_dependency_entries_must_be_pep508(self, entry):
        with pytest.raises(ScriptMetadataError, match="Invalid dependency"):
            read_script_metadata(f'# /// script\n# dependencies = ["{entry}"]\n# ///\n')

    def test_pep508_forms(self):
        meta = read_script_metadata(src('''
            # /// script
            # dependencies = [
            #   "httpx[socks,http2]>=0.28,<1",
            #   "pywin32; sys_platform == 'win32'",
            #   "pkg @ https://example.com/pkg-1.0.tar.gz",
            # ]
            # ///
        '''))
        httpx, pywin32, direct = meta.dependencies
        assert httpx.name == "httpx" and httpx.extras == {"socks", "http2"}
        assert str(pywin32.marker) == 'sys_platform == "win32"'
        assert direct.url == "https://example.com/pkg-1.0.tar.gz"

    def test_requires_python_must_be_string(self):
        with pytest.raises(ScriptMetadataError, match="must be a string"):
            read_script_metadata("# /// script\n# requires-python = 3.11\n# ///\n")

    def test_requires_python_must_be_valid_specifier(self):
        with pytest.raises(ScriptMetadataError, match="requires-python"):
            read_script_metadata('# /// script\n# requires-python = "3.11+"\n# ///\n')

    def test_requires_python_absent(self):
        meta = read_script_metadata('# /// script\n# dependencies = []\n# ///\n')
        assert meta.requires_python is None

    def test_tool_table(self):
        meta = read_script_metadata(src('''
            # /// script
            # [tool.toboggan]
            # name = "shell"
            # ///
        '''))
        assert meta.tool == {"toboggan": {"name": "shell"}}

    def test_tool_must_be_table(self):
        with pytest.raises(ScriptMetadataError, match="table"):
            read_script_metadata('# /// script\n# tool = "x"\n# ///\n')

    def test_unknown_fields_are_kept(self):
        meta = read_script_metadata('# /// script\n# extra-field = 1\n# ///\n')
        assert meta.unknown_fields == ["extra-field"]
        assert meta.raw["extra-field"] == 1

    def test_from_table_directly(self):
        meta = ScriptMetadata.from_table({"dependencies": ["rich"], "requires-python": ">=3"})
        assert meta.dependencies == (Requirement("rich"),)


class TestRequiresPython:
    """Checking ``requires-python`` against an interpreter version."""

    @pytest.mark.parametrize(
        ("spec", "version", "expected"),
        [
            (">=3.11", "3.11.0", True),
            (">=3.11", "3.10.14", False),
            (">=3.11,<3.13", "3.13.1", False),
            ("==3.12.*", "3.12.7", True),
            ("~=3.11", "4.0.0", False),
            (">=3.11", "3.14.0rc1", True),
            ("", "3.0.0", True),
        ],
    )
    def test_python_satisfied(self, spec, version, expected):
        meta = ScriptMetadata(requires_python=SpecifierSet(spec))
        assert meta.python_satisfied(version) is expected

    def test_absent_is_always_satisfied(self):
        assert ScriptMetadata().python_satisfied("2.7.18")

    def test_defaults_to_running_interpreter(self):
        current = f"{sys.version_info.major}.{sys.version_info.minor}"
        assert ScriptMetadata(requires_python=SpecifierSet(f"=={current}.*")).python_satisfied()
        assert not ScriptMetadata(requires_python=SpecifierSet("<3")).python_satisfied()

    def test_running_python_version(self):
        info = sys.version_info
        assert running_python_version().startswith(f"{info.major}.{info.minor}.{info.micro}")

    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            ((3, 12, 4, "final", 0), "3.12.4"),
            ((3, 15, 0, "alpha", 2), "3.15.0a2"),
            ((3, 15, 0, "beta", 1), "3.15.0b1"),
            ((3, 14, 0, "candidate", 1), "3.14.0rc1"),
        ],
    )
    def test_running_python_version_release_levels(self, monkeypatch, info, expected):
        fields = dict(zip(("major", "minor", "micro", "releaselevel", "serial"), info))
        monkeypatch.setattr(metadata, "sys", SimpleNamespace(version_info=SimpleNamespace(**fields)))
        assert running_python_version() == expected


def deps(*requirements: str) -> ScriptMetadata:
    """Build metadata declaring the given dependencies.

    Args:
        *requirements: PEP 508 requirement strings.

    Returns:
        The metadata.
    """
    return ScriptMetadata.from_table({"dependencies": list(requirements)})


def reasons(meta: ScriptMetadata, **environment: str) -> dict[str, str]:
    """Map each unsatisfied dependency name to its reason.

    Args:
        meta: Metadata to check.
        **environment: Marker variable overrides.

    Returns:
        ``{name: reason}`` for every unsatisfied dependency.
    """
    return {p.requirement.name: p.reason for p in meta.unsatisfied_dependencies(environment)}


class TestDependencies:
    """Checking declared dependencies against installed distributions."""

    def test_no_dependencies(self):
        assert ScriptMetadata().unsatisfied_dependencies() == []

    def test_not_installed(self, site_dir):
        assert reasons(deps("modwrap-test-absent")) == {"modwrap-test-absent": "not installed"}

    def test_installed(self, install_distribution):
        install_distribution("fakepkg", "1.2.0")
        assert reasons(deps("fakepkg", "fakepkg>=1", "fakepkg==1.2.*")) == {}

    def test_name_normalization(self, install_distribution):
        install_distribution("fake-pkg", "1.0")
        assert reasons(deps("Fake_Pkg", "fake.pkg", "FAKE-PKG")) == {}

    def test_version_mismatch(self, install_distribution):
        install_distribution("httpx", "0.28.1")
        problems = deps("httpx==0.27").unsatisfied_dependencies()

        assert len(problems) == 1
        assert problems[0].installed == "0.28.1"
        assert problems[0].reason == "installed 0.28.1 does not satisfy ==0.27"

    def test_installed_prerelease_satisfies_range(self, install_distribution):
        install_distribution("fakepkg", "2.0.0rc1")
        assert reasons(deps("fakepkg>=1")) == {}

    def test_invalid_installed_version(self, install_distribution):
        install_distribution("fakepkg", "not-a-version")
        assert reasons(deps("fakepkg>=1")) == {
            "fakepkg": "installed version 'not-a-version' is not a valid version, "
            "so it cannot be checked against >=1"
        }
        assert reasons(deps("fakepkg")) == {}

    def test_marker_not_applying_is_skipped(self, site_dir):
        meta = deps("modwrap-test-absent; python_version < '3'")
        assert reasons(meta) == {}

    def test_marker_environment_override(self, site_dir):
        meta = deps("modwrap-test-absent; sys_platform == 'win32'")
        assert reasons(meta, sys_platform="linux") == {}
        assert reasons(meta, sys_platform="win32") == {"modwrap-test-absent": "not installed"}

    def test_direct_reference_checks_presence_only(self, install_distribution):
        install_distribution("fakepkg", "1.0")
        assert reasons(deps("fakepkg @ https://example.com/fakepkg-9.9.tar.gz")) == {}

    def test_extra_with_missing_dependency(self, install_distribution):
        install_distribution(
            "fakepkg", "1.0",
            extras=["socks"],
            requires=["modwrap-test-socks; extra == 'socks'"],
        )
        problems = reasons(deps("fakepkg[socks]"))
        assert problems == {"fakepkg": "extra 'socks' needs modwrap-test-socks (not installed)"}

    def test_extra_with_installed_dependency(self, install_distribution):
        install_distribution("fakepkg", "1.0", extras=["socks"], requires=["socksdep>=2; extra == 'socks'"])
        install_distribution("socksdep", "2.5")
        assert reasons(deps("fakepkg[socks]")) == {}

    def test_extra_dependency_with_wrong_version(self, install_distribution):
        install_distribution("fakepkg", "1.0", extras=["socks"], requires=["socksdep>=2; extra == 'socks'"])
        install_distribution("socksdep", "1.0")
        assert reasons(deps("fakepkg[socks]")) == {
            "fakepkg": "extra 'socks' needs socksdep>=2 (installed 1.0 does not satisfy >=2)"
        }

    def test_extra_dependencies_not_requested_are_ignored(self, install_distribution):
        install_distribution("fakepkg", "1.0", extras=["socks"], requires=["modwrap-test-socks; extra == 'socks'"])
        assert reasons(deps("fakepkg")) == {}

    def test_base_dependencies_are_trusted(self, install_distribution):
        # Unconditional dependencies were the installer's job; not re-checked.
        install_distribution("fakepkg", "1.0", requires=["modwrap-test-absent"])
        assert reasons(deps("fakepkg")) == {}

    def test_extra_dependency_marker_combined_with_environment(self, install_distribution):
        install_distribution(
            "fakepkg", "1.0",
            extras=["win"],
            requires=["modwrap-test-win; extra == 'win' and sys_platform == 'win32'"],
        )
        assert reasons(deps("fakepkg[win]"), sys_platform="linux") == {}
        assert "fakepkg" in reasons(deps("fakepkg[win]"), sys_platform="win32")

    def test_nested_extras(self, install_distribution):
        install_distribution("outer", "1.0", extras=["all"], requires=["inner[x]; extra == 'all'"])
        install_distribution("inner", "1.0", extras=["x"], requires=["modwrap-test-leaf; extra == 'x'"])
        assert reasons(deps("outer[all]")) == {
            "outer": "extra 'all' needs inner[x] (extra 'x' needs modwrap-test-leaf (not installed))"
        }

    def test_cyclic_extras_terminate(self, install_distribution):
        install_distribution("aaa", "1.0", extras=["x"], requires=["bbb[x]; extra == 'x'"])
        install_distribution("bbb", "1.0", extras=["x"], requires=["aaa[x]; extra == 'x'"])
        assert reasons(deps("aaa[x]")) == {}

    def test_unknown_extra_is_ignored(self, install_distribution):
        install_distribution("fakepkg", "1.0")
        assert reasons(deps("fakepkg[nope]")) == {}

    def test_invalid_requires_dist_is_skipped(self, install_distribution):
        install_distribution("fakepkg", "1.0", extras=["x"], requires=["!!bad; extra == 'x'"])
        assert reasons(deps("fakepkg[x]")) == {}

    def test_order_is_declaration_order(self, site_dir):
        meta = deps("zzz-modwrap-absent", "aaa-modwrap-absent")
        names = [p.requirement.name for p in meta.unsatisfied_dependencies()]
        assert names == ["zzz-modwrap-absent", "aaa-modwrap-absent"]


class TestUnsatisfiedRequirementsError:
    """Error message and attributes."""

    def test_message(self):
        error = UnsatisfiedRequirementsError(
            "/plugins/mod.py",
            python_version="3.11.4",
            requires_python=SpecifierSet(">=3.12"),
            unsatisfied=[
                UnsatisfiedRequirement(Requirement("pyyaml>=6"), "not installed"),
                UnsatisfiedRequirement(Requirement("rich"), "not installed"),
            ],
            module_name="mod",
        )

        assert str(error).splitlines() == [
            "/plugins/mod.py declares requirements the running environment does not satisfy:",
            "  requires-python >=3.12 (running 3.11.4)",
            "  pyyaml>=6: not installed",
            "  rich: not installed",
        ]
        assert [str(p.requirement) for p in error.unsatisfied] == ["pyyaml>=6", "rich"]
        assert str(error.requires_python) == ">=3.12"
        assert error.python_version == "3.11.4"
        assert error.name == "mod"
        assert error.path == "/plugins/mod.py"
        assert isinstance(error, ImportError)

    def test_python_only(self):
        error = UnsatisfiedRequirementsError(
            "mod.py", python_version="3.11.4", requires_python=SpecifierSet(">=3.12")
        )
        assert error.unsatisfied == ()
        assert str(error).splitlines() == [
            "mod.py declares requirements the running environment does not satisfy:",
            "  requires-python >=3.12 (running 3.11.4)",
        ]

