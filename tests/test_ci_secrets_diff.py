#!/usr/bin/env python3
"""Integration tests for the added-lines-only secret scanner."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import ci_secrets_diff
from scripts.ci_secrets_diff import ScanError, scan

SCANNER = os.environ.get("GITLEAKS_BIN") or shutil.which("gitleaks")
pytestmark = pytest.mark.skipif(not SCANNER, reason="Gitleaks integration binary is not installed")

# Test-only deterministic custom rule; production workflow uses Gitleaks defaults.
CANARY = "CANARY_" + "A" * 32
CONFIG = '''title = "CI scanner integration test"
[[rules]]
id = "ci-canary"
description = "Test-only canary"
regex = ''' + '"' + r'CANARY_[A-Z]{32}' + '"' + '''
entropy = 0
keywords = ["CANARY"]
'''


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.path.mkdir()
        self.env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "CI Test",
            "GIT_AUTHOR_EMAIL": "ci@example.invalid",
            "GIT_COMMITTER_NAME": "CI Test",
            "GIT_COMMITTER_EMAIL": "ci@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.call("init", "--quiet", "--initial-branch=main", "--template=")
        self.call("config", "user.name", "CI Test")
        self.call("config", "user.email", "ci@example.invalid")
        self.call("config", "commit.gpgsign", "false")
        (self.path / ".gitleaks.toml").write_text(CONFIG, encoding="utf-8")
        self.write("baseline.txt", "safe baseline\n")
        self.commit("base")
        self.base = self.call("rev-parse", "HEAD")

    def call(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args], env=self.env,
            text=True, capture_output=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    def write(self, name: str, content: str) -> None:
        (self.path / name).write_text(content, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.call("add", "--all")
        self.call("commit", "--quiet", "-m", message)
        return self.call("rev-parse", "HEAD")

    def scan(self, head: str) -> list[dict]:
        return scan(self.path, Path(SCANNER), self.base, head, config=self.path / ".gitleaks.toml")


def make_repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


def test_clean_diff_has_no_findings(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.write("safe.txt", "ordinary text\n")
    assert repo.scan(repo.commit("safe change")) == []


def test_added_secret_is_reported_without_secret_value(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.write("changed.txt", f"added {CANARY}\n")
    findings = repo.scan(repo.commit("add canary"))
    assert [(f["rule_id"], f["file"], f["line"]) for f in findings] == [
        ("ci-canary", "changed.txt", 1)
    ]
    assert CANARY not in json.dumps(findings)


def test_unicode_filename_is_preserved_in_findings(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    filename = "配置-新增.py"
    repo.write(filename, f"added {CANARY}\n")
    findings = repo.scan(repo.commit("add canary under Unicode path"))
    assert [(f["file"], f["line"]) for f in findings] == [(filename, 1)]


def test_secret_only_in_base_and_deleted_is_not_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.write("baseline.txt", f"old {CANARY}\n")
    repo.base = repo.commit("old baseline secret")
    (repo.path / "baseline.txt").unlink()
    assert repo.scan(repo.commit("delete old secret")) == []


def test_secret_added_then_removed_before_head_is_not_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.write("transient.txt", f"transient {CANARY}\n")
    repo.commit("introduce then remove in PR history")
    (repo.path / "transient.txt").unlink()
    assert repo.scan(repo.commit("remove before final PR tree")) == []


def test_merge_resolution_secret_in_final_tree_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.call("checkout", "-b", "feature")
    repo.write("resolved.txt", "feature version\n")
    feature = repo.commit("feature side")
    repo.call("checkout", "main")
    repo.write("resolved.txt", "main version\n")
    main_side = repo.commit("main side")
    proc = subprocess.run(
        ["git", "-C", str(repo.path), "merge", "--no-ff", "feature", "-m", "merge"],
        env=repo.env, text=True, capture_output=True, check=False,
    )
    assert proc.returncode == 1, proc.stderr
    repo.write("resolved.txt", f"resolved with {CANARY}\n")
    repo.call("add", "resolved.txt")
    repo.call("commit", "--quiet", "-m", "resolve conflict")
    merge_head = repo.call("rev-parse", "HEAD")
    parents = repo.call("rev-list", "--parents", "-n", "1", merge_head).split()
    assert parents[1:] == [main_side, feature]
    assert len(repo.scan(merge_head)) == 1


def test_missing_or_zero_sha_fails_closed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    with pytest.raises(ScanError):
        scan(repo.path, Path(SCANNER), "0" * 40, repo.base)


def test_inherited_git_index_does_not_change_callers_index(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "scan-repo").mkdir()
    (tmp_path / "caller-repo").mkdir()
    repo = make_repo(tmp_path / "scan-repo")
    caller = make_repo(tmp_path / "caller-repo")
    caller.write("private-staged.txt", "user staged work\n")
    caller.call("add", "private-staged.txt")
    index = caller.path / ".git" / "index"
    before = index.read_bytes()
    repo.write("scan.txt", f"added {CANARY}\n")
    head = repo.commit("scan canary")
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    assert repo.scan(head)
    assert index.read_bytes() == before
    assert caller.call("diff", "--cached", "--name-only") == "private-staged.txt"


def test_git_and_scanner_subprocesses_have_timeouts(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path)
    repo.write("slow.txt", "safe\n")
    head = repo.commit("safe")
    monkeypatch.setattr(ci_secrets_diff, "SCANNER_TIMEOUT_SECONDS", 0.05)
    original_run = subprocess.run

    def timeout_scanner(command, **kwargs):
        if command[0] == str(Path(SCANNER).resolve()):
            assert kwargs["timeout"] == 0.05
            raise subprocess.TimeoutExpired(command, 0.05)
        return original_run(command, **kwargs)

    with patch.object(ci_secrets_diff.subprocess, "run", side_effect=timeout_scanner):
        with pytest.raises(ScanError, match="Gitleaks scan timed out"):
            scan(repo.path, Path(SCANNER), repo.base, head)
    monkeypatch.setattr(ci_secrets_diff, "GIT_TIMEOUT_SECONDS", 0.05)

    def timeout_git(command, **kwargs):
        if command[0] == "git":
            assert kwargs["timeout"] == 0.05
            raise subprocess.TimeoutExpired(command, 0.05)
        return original_run(command, **kwargs)

    with patch.object(ci_secrets_diff.subprocess, "run", side_effect=timeout_git):
        with pytest.raises(ScanError, match="Git command cat-file timed out"):
            ci_secrets_diff.validate_sha(repo.path, repo.base)
