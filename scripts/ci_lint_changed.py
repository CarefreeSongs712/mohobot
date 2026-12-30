#!/usr/bin/env python3
"""Run Ruff on Python paths differing between two exact Git commits."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
_SHA_PATTERN = re.compile(r"[0-9a-f]{40}\Z")


class LintError(RuntimeError):
    """Raised when the requested Git range cannot be linted reliably."""


def _validate_commit(repo: Path, revision: str) -> None:
    if not _SHA_PATTERN.fullmatch(revision) or revision == "0" * 40:
        raise LintError("base/head must be nonzero full commit SHAs")
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
        cwd=repo,
        check=False,
        capture_output=True,
    )
    if result.returncode:
        raise LintError(f"commit {revision} is unavailable in the local repository")


def changed_python_files(base: str, head: str, *, repo: Path = REPO_ROOT) -> list[str]:
    """Return added, copied, modified, and renamed Python paths in base..head."""
    repo = Path(repo)
    _validate_commit(repo, base)
    _validate_commit(repo, head)
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "-z",
            "--diff-filter=ACMR",
            f"{base}..{head}",
            "--",
            "*.py",
        ],
        cwd=repo,
        check=False,
        capture_output=True,
    )
    if result.returncode:
        raise LintError(f"git diff failed with exit code {result.returncode}")
    files = [os.fsdecode(raw_path) for raw_path in result.stdout.split(b"\0") if raw_path]
    if any("\n" in path for path in files):
        raise LintError("Python file names containing newlines are unsupported")
    return files


def ruff_command(files: list[str]) -> list[str]:
    """Build the Ruff invocation with an option terminator before paths."""
    return [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--isolated",
        "--select",
        "E4,E7,E9,F",
        "--ignore",
        "E402",
        "--",
        *files,
    ]


def lint_changed_files(
    base: str,
    head: str,
    *,
    repo: Path = REPO_ROOT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    files = changed_python_files(base, head, repo=repo)
    if not files:
        print("No Python files changed.")
        return 0
    print(f"Linting {len(files)} changed Python file(s):")
    for path in files:
        print(f"  {path}")
    result = runner(ruff_command(files), cwd=repo, check=False)
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: ci_lint_changed.py BASE_SHA HEAD_SHA", file=sys.stderr)
        return 2
    try:
        return lint_changed_files(args[0], args[1])
    except LintError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
