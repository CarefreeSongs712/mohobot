"""Regression tests for the Linux CI harness failure-report behavior."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "scripts" / "ci_linux_test_suite.sh"


def test_legacy_runner_delegates_to_pytest_and_propagates_exit_code(monkeypatch) -> None:
    import runpy
    import sys

    runner = ROOT / "tests" / "_run_all.py"
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, returncode=7)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "executable", "/test/python")
    monkeypatch.setattr(sys, "argv", [str(runner)])
    try:
        runpy.run_path(str(runner), run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 7
    else:
        raise AssertionError("legacy wrapper must propagate the pytest exit code")

    command, kwargs = calls[0]
    assert command == [
        "/test/python", "-m", "pytest", "-q", "tests",
        "--ignore=tests/test_concurrency.py",
        "--ignore-glob=tests/test_friend_audit_fixes.py",
    ]
    assert kwargs["cwd"] == ROOT
    assert kwargs["check"] is False


def test_pytest_timeout_replaces_stale_success_junit_with_failure(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "junit.xml").write_text(
        '<?xml version="1.0"?><testsuite tests="1" failures="0" errors="0">'
        '<testcase classname="old" name="old"/></testsuite>',
        encoding="utf-8",
    )
    fake_python = tmp_path / "fake-python"
    fake_python.write_text(
        "#!/bin/sh\n"
        "case \" $* \" in *\" -m pytest \"*) exit 124 ;; esac\n"
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_python.chmod(0o755)

    result = subprocess.run(
        ["bash", str(HARNESS)],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHON_BIN": str(fake_python),
            "SKIP_DEPENDENCY_INSTALL": "true",
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    junit = (artifacts / "junit.xml").read_text(encoding="utf-8")
    assert 'failures="1"' in junit
    assert 'message="pytest process exited with code 124"' in junit
    assert "did not produce a complete failing JUnit report" in junit
