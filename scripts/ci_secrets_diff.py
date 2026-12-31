#!/usr/bin/env python3
"""Scan only added lines between two Git trees; publish no source snippets."""

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

FINDINGS_EXIT = 42  # Distinguish findings from Gitleaks' operational errors (1).
GIT_TIMEOUT_SECONDS = 60
SCANNER_TIMEOUT_SECONDS = 300
ISOLATION_ENV_VARS = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
    "GITLEAKS_CONFIG",
    "GITLEAKS_CONFIG_TOML",
}


def _subprocess_env() -> dict[str, str]:
    """Preserve tool discovery while excluding caller-controlled repo/config paths."""
    return {key: value for key, value in os.environ.items() if key not in ISOLATION_ENV_VARS}


class ScanError(Exception):
    """A scan did not finish reliably and must not pass the gate."""


def git(repo: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, env=_subprocess_env(), timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ScanError(f"Git command {args[0]} timed out.") from exc
    if proc.returncode:
        raise ScanError(f"Git command {args[0]} failed (exit {proc.returncode}).")
    return proc.stdout.strip()


def validate_sha(repo: Path, sha: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
        raise ScanError("Expected a non-zero, full GitHub commit SHA for each endpoint.")
    git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    return sha


def scan(
    repo: Path, scanner: Path, base: str, head: str, *,
    config: Path | None = None,
) -> list[dict]:
    base = validate_sha(repo, base)
    head = validate_sha(repo, head)

    # Point a disposable Git index at the head tree, and HEAD at the comparison
    # tree. Gitleaks --staged consumes the actual zero-context diff, retaining
    # file/line metadata without traversing commits or materializing PR files.
    objects = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="mohobot-secrets-diff-") as tmp:
        isolated = Path(tmp)
        git(isolated, "init", "--quiet", "--initial-branch=comparison", "--template=")
        git_dir = isolated / ".git"
        (git_dir / "objects" / "info" / "alternates").write_bytes((objects + "\n").encode("utf-8"))
        (git_dir / "info").mkdir(exist_ok=True)
        # Use Git's builtin text/binary detection, not PR-supplied diff drivers
        # or attributes that can reclassify text as binary.
        (git_dir / "info" / "attributes").write_text("* !diff\n", encoding="utf-8")
        git(isolated, "update-ref", "HEAD", base)
        git(isolated, "read-tree", head)
        raw_report = isolated / "raw.json"
        env = _subprocess_env()
        cmd = [str(scanner.resolve()), "git", "--staged", "--redact=100", "--no-banner", "--no-color",
               "--ignore-gitleaks-allow", "--exit-code", str(FINDINGS_EXIT), "--report-format", "json",
               "--report-path", str(raw_report)]
        if config is not None:
            cmd.extend(["--config", str(config.resolve())])
        try:
            proc = subprocess.run(
                cmd,
                cwd=isolated, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=False, timeout=SCANNER_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise ScanError("Gitleaks scan timed out.") from exc
        if proc.returncode not in {0, FINDINGS_EXIT}:
            raise ScanError(f"Gitleaks did not complete the scan (exit {proc.returncode}).")
        try:
            raw = json.loads(raw_report.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or bool(raw) != (proc.returncode == FINDINGS_EXIT):
                raise ValueError
            # Even a --redact report is untrusted. Export only location and rule,
            # never Secret, Match, Line, commit metadata, or raw scanner logs.
            findings = [{"rule_id": row["RuleID"], "file": row["File"], "line": row["StartLine"]} for row in raw]
            if any(not re.fullmatch(r"[a-z0-9-]+", f["rule_id"]) or not isinstance(f["file"], str)
                   or not f["file"] or type(f["line"]) is not int or f["line"] < 1 for f in findings):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ScanError("Gitleaks produced a missing, malformed, or inconsistent report.") from exc
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--scanner", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        findings = scan(Path.cwd(), args.scanner, args.base, args.head, config=args.config)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")
    except ScanError as exc:
        print(f"Secret scan failed: {exc}")
        return 2
    except OSError:
        print("Secret scan could not start or write the result.")
        return 2
    print(f"Secret scan completed: {len(findings)} finding(s).")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
