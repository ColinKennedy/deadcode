#!/usr/bin/env python3
"""Run this project's checks, locally or in CI.

    python scripts/check.py                     # everything
    python scripts/check.py rust                # fmt, clippy, test
    python scripts/check.py python              # ruff, ruff-format, mypy, privata
    python scripts/check.py pytest              # legacy suite on every Python
    python scripts/check.py pytest --python 3.12   # ...or just one
    python scripts/check.py parity              # Rust CLI vs legacy-python
    python scripts/check.py upstream            # legacy-python's tests vs the Rust CLI
    python scripts/check.py --list

The GitHub workflow invokes these exact commands, so CI and local runs cannot
drift apart.

Deliberately stdlib-only and dependency-free, so it runs under any Python
without an install step. It shells out to `cargo` for Rust and to `uv` for
Python. `uv` is what makes the version matrix cheap: it fetches whichever
interpreter a check asks for, so `pytest` can run on 3.10 through 3.14 from a
single command on any OS. The legacy-python/Makefile cannot do this -- it
hardcodes Unix `.venv/bin/` paths and needs `make`.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

_ROOT = Path(__file__).resolve().parent.parent
_LEGACY = _ROOT / "legacy-python"

# Oldest supported (legacy-python's `requires-python`) through newest released.
# Keep in sync with the classifiers in legacy-python/pyproject.toml and the
# matrix in .github/workflows/ci.yml.
_PYTHON_VERSIONS = ["3.10", "3.11", "3.12", "3.13", "3.14"]

# Interpreter used for checks that analyse code rather than run it. Any version
# gives the same answer, so this only needs to be one the tools install on.
_LINT_PY = "3.12"


class _Check:
    """One named check and the command that runs it."""
    def __init__(
        self,
        name: str,
        group: str,
        summary: str,
        command: list[str] | Callable[[], list[str]] | Callable[[str], list[str]],
        cwd: Path,
        per_python: bool = False,
    ) -> None:
        """Describe a check: its command, where it runs and how it is listed."""
        self.name = name
        self.group = group
        self.summary = summary
        self.command = command
        self.cwd = cwd
        # True => runs once per entry in PYTHON_VERSIONS; `command` is a
        # callable taking the version.
        self.per_python = per_python


def _pinned(package: str) -> str:
    """Return `package==version` using legacy-python's pinned dev requirements.

    Read at runtime rather than duplicated here, so the pins stay in one place.
    Only the tool itself is installed -- pulling the whole requirements file
    would drag in cffi, which has no wheel for the newest interpreters and
    fails to build from source.
    """
    requirements = (_LEGACY / "requirements-dev.txt").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(package)}==(\S+)$", requirements, re.MULTILINE)

    return f"{package}=={match.group(1)}" if match else package


def _lint(tool: str, *args: str) -> list[str]:
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", _pinned(tool), tool, *args,
    ]


def _privata() -> list[str]:
    """Build the privacy check; the `privatable` package provides `privata`."""
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", "privatable~=0.16.1", "privata", ".",
    ]


def _wanna_split() -> list[str]:
    """Build the function-splitting check."""
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", "wanna-split~=0.1.2", "wanna-split", ".",
    ]


def _make_space() -> list[str]:
    """Build the check for blank lines around control flow."""
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", "make-space~=0.1.4", "make-space", "check", ".",
    ]


def _colint() -> list[str]:
    """Build the project-rules check.

    colint has no setting to exclude folders, so it is given the one folder to
    check: everything else is legacy-python or test input.
    """
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", "colint~=0.22.0", "colint", "scripts",
    ]


def _mypy() -> list[str]:
    """Build the mypy command for legacy-python.

    The package's runtime imports must be resolvable, or mypy reports
    `import-not-found` for them rather than checking the code.
    `importlib-metadata` is not a runtime dependency -- deadcode/__init__.py only
    falls back to it when the stdlib `importlib.metadata` is missing -- but mypy
    analyses both branches of that try/except, so it must be present to type-check.
    """
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", _pinned("mypy"),
        "--with-requirements", "requirements.txt",
        "--with", "importlib-metadata",
        "mypy", "deadcode",
    ]


def _mypy_scripts() -> list[str]:
    """Build the mypy command for scripts/, which imports pytest."""
    return [
        "uv", "run", "--quiet", "--no-project", "-p", _LINT_PY,
        "--with", _pinned("mypy"), "--with", _pinned("pytest"),
        "mypy",
    ]


def _pytest(version: str) -> list[str]:
    # Project mode (no --no-project) so the package is installed:
    # deadcode/__init__.py resolves __version__ from installed metadata and
    # raises on import without it.
    return [
        "uv", "run", "--quiet", "-p", version,
        "--with", _pinned("pytest"), "--with", _pinned("pytest-cov"),
        # The preserved upstream suite validates the repository's
        # pre-commit configuration and imports PyYAML for that test.
        "--with", _pinned("pyyaml"),
        "pytest", "-q",
    ]


def _parity() -> list[str]:
    # Project mode, so legacy-python's `deadcode` is installed and importable:
    # scripts/parity.py runs it in its own interpreter.
    return ["uv", "run", "--quiet", "-p", _LINT_PY, "python", str(_ROOT / "scripts" / "parity.py")]


def _upstream() -> list[str]:
    # Project mode for the same reason as `_parity`; pytest (and PyYAML, for
    # the pre-commit configuration test) come from the pins.
    return [
        "uv", "run", "--quiet", "-p", _LINT_PY,
        "--with", _pinned("pytest"), "--with", _pinned("pyyaml"),
        "python", str(_ROOT / "scripts" / "upstream_tests.py"),
    ]


def _checks() -> tuple[_Check, ...]:
    """Return every check, in the order they run and are listed."""
    return (
        _Check("fmt", "rust", "cargo fmt --check", ["cargo", "fmt", "--check"], _ROOT),
        _Check("clippy", "rust", "cargo clippy (warnings denied)",
              ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"], _ROOT),
        _Check("test", "rust", "cargo test", ["cargo", "test"], _ROOT),
        _Check("deadcode", "python", "deadcode, built from this tree, on itself",
              ["cargo", "run", "--quiet", "--", "."], _ROOT),
        _Check("privata-scripts", "python", "public names that could be private (scripts)",
               _privata, _ROOT / "scripts"),
        _Check("wanna-split", "python", "statements worth extracting into helpers",
               _wanna_split, _ROOT),
        _Check("make-space", "python", "blank lines around control flow",
               _make_space, _ROOT),
        _Check("colint", "python", "project rules (scripts)", _colint, _ROOT),
        _Check("ruff", "python", "ruff lint (scripts and legacy-python)",
              lambda: _lint("ruff", "check", "."), _ROOT),
        _Check("ruff-format", "python", "ruff format --check (legacy-python)",
              lambda: _lint("ruff", "format", "--check", "deadcode", "tests"), _LEGACY),
        _Check("mypy", "python", "mypy (legacy-python)", _mypy, _LEGACY),
        _Check("mypy-scripts", "python", "mypy (scripts)", _mypy_scripts, _ROOT),
        _Check("pytest", "python", "legacy test suite, per Python version",
              _pytest, _LEGACY, per_python=True),
        _Check("parity", "parity", "Rust CLI vs legacy-python on tests/parity cases",
              _parity, _LEGACY),
        _Check("upstream", "parity", "legacy-python's pytest suite against the Rust CLI",
              _upstream, _LEGACY),
    )


def _matching(checks: tuple[_Check, ...], selector: str) -> list[_Check]:
    """Return the checks `selector` names, exiting if it names none."""
    matches = [c for c in checks if selector in (c.name, c.group)]

    if not matches:
        known = [*sorted({c.group for c in checks}), *(c.name for c in checks)]
        sys.exit(f"unknown check {selector!r}. Known: {', '.join(known)}")

    return matches


def _resolve(selectors: list[str]) -> list[_Check]:
    """Return the checks named by check or group names, or all of them."""
    checks = _checks()

    if not selectors:
        return list(checks)

    chosen = [c for selector in selectors for c in _matching(checks, selector)]

    return [c for c in checks if c in chosen]


def _run_one(label: str, command: list[str], cwd: Path) -> bool:
    """Run one check command and return whether it passed."""
    if shutil.which(command[0]) is None:
        # A missing toolchain must never look like success.
        print(f"  FAIL  {label}: {command[0]!r} not found on PATH")

        return False

    print(f"\n=== {label}")
    print(f"    $ {' '.join(command)}   (in {cwd.name or '.'})")
    started = time.monotonic()
    completed = subprocess.run(command, cwd=cwd, check=False)
    elapsed = time.monotonic() - started

    if completed.returncode == 0:
        print(f"    PASS ({elapsed:.1f}s)")

        return True

    print(f"    FAIL ({elapsed:.1f}s) exit={completed.returncode}")

    return False


def _parse_args() -> argparse.Namespace:
    """Read which checks to run, on which Python, or whether to only list them."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("checks", nargs="*", help="check or group names; default all")
    parser.add_argument(
        "--python", metavar="VER",
        help=f"restrict per-version checks to one interpreter ({', '.join(_PYTHON_VERSIONS)})",
    )
    parser.add_argument("--list", action="store_true", help="list checks and exit")

    return parser.parse_args()


def _list_checks() -> None:
    """Print every check with its group, marking the ones run once per Python."""
    checks = _checks()
    width = max(len(c.name) for c in checks)

    for check in checks:
        suffix = f"  [x{len(_PYTHON_VERSIONS)} versions]" if check.per_python else ""
        print(f"  {check.name:<{width}}  [{check.group}]  {check.summary}{suffix}")


def _run_checks(args: argparse.Namespace) -> dict[str, bool]:
    """Run the selected checks in order and return whether each one passed."""
    results = {}

    for check in _resolve(args.checks):
        if check.per_python:
            per_version = cast("Callable[[str], list[str]]", check.command)
            versions: list[str] = [args.python] if args.python else _PYTHON_VERSIONS

            for version in versions:
                label = f"{check.name} (Python {version}): {check.summary}"
                results[f"{check.name} py{version}"] = _run_one(
                    label, per_version(version), check.cwd
                )
        else:
            command = (
                cast("Callable[[], list[str]]", check.command)()
                if callable(check.command)
                else check.command
            )
            results[check.name] = _run_one(f"{check.name}: {check.summary}", command, check.cwd)

    return results


def _main() -> int:
    """Run the selected checks and print a summary."""
    args = _parse_args()

    if args.list:
        _list_checks()

        return 0

    if args.python and args.python not in _PYTHON_VERSIONS:
        sys.exit(f"unknown Python {args.python!r}. Known: {', '.join(_PYTHON_VERSIONS)}")

    results = _run_checks(args)

    print("\n" + "=" * 60)

    for name, ok in results.items():
        print(f"  {'ok  ' if ok else 'FAIL'}  {name}")

    failed = [name for name, ok in results.items() if not ok]

    if failed:
        print(f"\n{len(failed)} failed: {', '.join(failed)}")

        return 1

    print(f"\nall {len(results)} checks passed")

    return 0


if __name__ == "__main__":
    sys.exit(_main())
