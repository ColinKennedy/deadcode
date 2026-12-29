"""Pytest plugin: run legacy-python's test suite against the Rust binary.

    cargo build
    cd legacy-python
    export DEADCODE_RUST_BINARY=../target/debug/deadcode PYTHONPATH=../scripts
    python -m pytest -p rust_main_plugin -p no:cacheprovider tests

Upstream's end-to-end tests call `deadcode.cli.main` / `print_main` with an
in-memory `virtual_file_system` fixture (or a real `project_directory`). This
plugin replaces both entry points with ones that write the virtual files to a
temporary directory, run the Rust binary there, and report back what it wrote
or deleted, so the tests' own assertions judge the Rust output unchanged.

Tests that call internal Python functions directly keep testing Python; only
the CLI entry points are swapped.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Protocol, cast

import deadcode.cli
import pytest
from deadcode.utils.fix_indent import fix_indent

_BINARY = Path(os.environ["DEADCODE_RUST_BINARY"])
_LEGACY_ROOT = Path(deadcode.cli.__file__).resolve().parent.parent
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_WELL_DONE = "Well done! ✨ \U0001f680 ✨"
# Options that take no value; every other `--option` consumes the next token.
_FLAGS = {
    "--fix", "--dry", "--no-color", "--quiet", "--count", "--verbose", "-v",
    "--version", "-V", "--ignore-non-self-attributes", "--ignore-class-attributes",
}


class _VirtualFileSystem(Protocol):
    """The parts of the legacy `VirtualFileSystem` fixture used here."""

    files: dict[str, bytes]
    updated_files: dict[str, bytes]

    def os_remove(self, filename: str) -> object:
        """Record that a file was removed."""


def _virtual_file_system() -> _VirtualFileSystem | None:
    """The active `virtual_file_system` fixture, found through the mock it installs."""
    finder = vars(deadcode.cli)["find_python_filenames"]
    side_effect = getattr(finder, "side_effect", None)

    return cast("_VirtualFileSystem | None", getattr(side_effect, "__self__", None))


def _analyse_current_directory(args: list[str]) -> list[str]:
    """Keep the options, replace the first path with `.` and drop other paths."""
    rewritten: list[str] = []
    takes_value = False

    for arg in args:
        if takes_value:
            rewritten.append(arg)
            takes_value = False
        elif arg.startswith("-"):
            rewritten.append(arg)
            takes_value = "=" not in arg and arg not in _FLAGS
        elif "." not in rewritten:
            rewritten.append(".")

    return rewritten


def _write_virtual_files(vfs: _VirtualFileSystem, root: Path) -> dict[str, bytes]:
    """Write the virtual files under `root` and return what each one holds."""
    written: dict[str, bytes] = {}

    for name, content in vfs.files.items():
        path = root / name.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        # The virtual file system's `readlines()` (what upstream diffs
        # and fixes) ends every line, the last included, with a newline.
        content = fix_indent(content) or b""

        if content and not content.endswith(b"\n"):
            content += b"\n"

        written[name] = content
        path.write_bytes(written[name])

    return written


def _record_changes(vfs: _VirtualFileSystem, root: Path, written: dict[str, bytes]) -> None:
    """Tell `vfs` which of the `written` files were since removed or rewritten."""
    for name, before in written.items():
        path = root / name.lstrip("/")

        if not path.exists():
            vfs.os_remove(name)
        elif (after := path.read_bytes()) != before:
            vfs.updated_files[name] = after


def _run(command_line_args: list[str] | None) -> tuple[str, int]:
    args = list(command_line_args or [])
    vfs = _virtual_file_system()

    if vfs is None:
        completed = _invoke(args, Path.cwd())

        return completed

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        # Configuration tests write a real pyproject.toml into the working
        # directory next to their virtual files; legacy-python's own (the
        # working directory of every other test) is not part of the test.
        pyproject = Path.cwd() / "pyproject.toml"

        if pyproject.is_file() and Path.cwd() != _LEGACY_ROOT:
            (root / "pyproject.toml").write_bytes(pyproject.read_bytes())

        written = _write_virtual_files(vfs, root)

        # The virtual file system feeds every file to deadcode regardless of
        # path arguments, so analyse the whole directory instead: the first
        # path argument becomes `.`, and the rest are dropped.
        rewritten = _analyse_current_directory(args)
        completed = _invoke(rewritten, root)

        _record_changes(vfs, root, written)

    return completed


def _invoke(args: list[str], cwd: Path) -> tuple[str, int]:
    completed = subprocess.run(
        [str(_BINARY), *args], cwd=cwd, capture_output=True, encoding="utf-8", check=False
    )
    # `println!` adds the one newline upstream's returned message lacks.
    output = completed.stdout.removesuffix("\n")

    if "--no-color" in args:
        output = _ANSI.sub("", output)

    return output, completed.returncode


def _main(command_line_args: list[str] | None = None) -> str | None:
    """Stand in for `deadcode.cli.main`, using the Rust binary."""
    output, status = _run(command_line_args)

    if status == 0 and output in ("", _WELL_DONE):
        return None

    return output


def _print_main(command_line_args: list[str] | None = None) -> int:
    """Stand in for `deadcode.cli.print_main`, using the Rust binary."""
    output, status = _run(command_line_args)

    if output:
        print(output)

    return status


def pytest_configure(config: pytest.Config) -> None:
    """Swap the legacy entry points for the Rust ones before tests run."""
    deadcode.cli.main = _main
    deadcode.cli.print_main = _print_main
