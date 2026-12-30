"""Offline regression tests for changed-file lint range selection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import ci_lint_changed


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "--all")
    _git(repo, "-c", "user.name=CI test", "-c", "user.email=ci@example.invalid", "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def divergent_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "module.py").write_text("BASE = 1\n", encoding="utf-8")
    common = _commit(repo, "common")

    _git(repo, "checkout", "-q", "-b", "base")
    (repo / "module.py").write_text("BASE = 2\n", encoding="utf-8")
    base = _commit(repo, "base-side change")

    _git(repo, "checkout", "-q", "-b", "head", common)
    # This path is intentionally unchanged on head. Direct tree comparison must
    # include it because it differs from the divergent base tree; merge-base
    # comparison (base...head) incorrectly omits it.
    (repo / "head.py").write_text("HEAD = 1\n", encoding="utf-8")
    head = _commit(repo, "head-side change")
    return repo, base, head


def test_changed_python_files_compares_divergent_trees_directly(
    divergent_repo: tuple[Path, str, str],
) -> None:
    repo, base, head = divergent_repo

    files = ci_lint_changed.changed_python_files(base, head, repo=repo)

    assert files == ["head.py", "module.py"]


def test_ruff_arguments_terminate_options_before_leading_dash_path() -> None:
    command = ci_lint_changed.ruff_command(["-leading.py", "pkg/normal.py"])

    separator = command.index("--")
    assert command[separator + 1 :] == ["-leading.py", "pkg/normal.py"]


def test_lint_runner_passes_leading_dash_path_after_separator(
    divergent_repo: tuple[Path, str, str],
) -> None:
    repo, base, _ = divergent_repo
    (repo / "-leading.py").write_text("VALUE = 1\n", encoding="utf-8")
    head = _commit(repo, "add option-like filename")
    captured: list[str] = []

    def runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        captured.extend(command)
        return subprocess.CompletedProcess(command, 0)

    result = ci_lint_changed.lint_changed_files(base, head, repo=repo, runner=runner)

    assert result == 0
    separator = captured.index("--")
    assert "-leading.py" in captured[separator + 1 :]
