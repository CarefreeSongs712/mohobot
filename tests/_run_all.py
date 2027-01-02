"""Compatibility entry point for the full pytest suite.

Prefer ``python -m pytest`` directly for new workflows. This script remains for
release checklists that historically invoked ``tests/_run_all.py``; the separately
run concurrency and friend-audit suites are excluded to avoid duplicate work.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "tests",
        "--ignore=tests/test_concurrency.py",
        "--ignore-glob=tests/test_friend_audit_fixes.py",
    ]
    return subprocess.run(command, cwd=root, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
