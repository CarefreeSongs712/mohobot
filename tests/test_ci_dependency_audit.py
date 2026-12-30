#!/usr/bin/env python3
"""Offline regression tests for scripts/ci_dependency_audit.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile

import pytest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci_dependency_audit.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ci_dependency_audit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@contextmanager
def _fake_process(module, reports: list[tuple[int, dict | str]]):
    calls: list[list[str]] = []
    queue = list(reports)
    original = module._run_process

    def run(command: list[str], *, timeout: int, label: str):
        calls.append(command)
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "pip-audit 2.10.1\n", "")
        assert queue, f"unexpected audit command: {command}"
        returncode, payload = queue.pop(0)
        stdout = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    module._run_process = run
    try:
        yield calls
    finally:
        module._run_process = original


def _report(*dependencies: dict) -> dict:
    return {"dependencies": list(dependencies), "fixes": []}


def _dep(name: str, version: str, *vuln_ids: str) -> dict:
    return {
        "name": name,
        "version": version,
        "vulns": [{"id": vuln_id, "fix_versions": []} for vuln_id in vuln_ids],
    }


def _baseline(records: list[dict]) -> dict:
    return {"schema_version": 1, "records": records}


def _record(
    *, scope: str = "root-runtime", package: str = "demo-pkg", version: str = "1.0",
    vulnerability_id: str = "PYSEC-TEST-1",
) -> dict:
    return {
        "scope": scope,
        "package": package,
        "version": version,
        "vulnerability_id": vulnerability_id,
        "owner": "security-maintainer",
        "reason": "Reviewed synthetic test record",
        "review_date": "2026-12-28",
    }


def _run_case(module, tmp: Path, baseline: dict, report: dict | str, rc: int) -> tuple[int, dict]:
    scope_paths = {}
    for scope in ("root-runtime", "root-dev", "meme-plugin-dev"):
        path = tmp / scope / "site-packages"
        path.mkdir(parents=True)
        scope_paths[scope] = path
    baseline_path = tmp / "baseline.json"
    json_out = tmp / "audit.json"
    text_out = tmp / "audit.txt"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    safe_report = _report(_dep("safe-package", "1.0"))
    reports = [(rc, report), (0, safe_report), (0, safe_report)]
    with _fake_process(module, reports) as calls:
        result = module.main(
            [
                "--scope", f"root-runtime={scope_paths['root-runtime']}",
                "--scope", f"root-dev={scope_paths['root-dev']}",
                "--scope", f"meme-plugin-dev={scope_paths['meme-plugin-dev']}",
                "--baseline", str(baseline_path),
                "--json-out", str(json_out),
                "--text-out", str(text_out),
                "--pip-audit", "/isolated/pip-audit",
            ]
        )
    assert calls[0] == ["/isolated/pip-audit", "--version"]
    expected_scopes = ("root-runtime", "root-dev", "meme-plugin-dev")
    for index, audit_command in enumerate(calls[1:]):
        scope = expected_scopes[index]
        assert "--strict" in audit_command
        assert audit_command[audit_command.index("--format") + 1] == "json"
        assert audit_command[audit_command.index("--path") + 1] == str(scope_paths[scope].resolve())
    assert text_out.exists()
    return result, json.loads(json_out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("schema_version", [True, 1.0, "1"])
def test_baseline_requires_exact_integer_schema_version(schema_version: object) -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "baseline.json"
        path.write_text(json.dumps({"schema_version": schema_version, "records": []}), encoding="utf-8")

        with pytest.raises(module.AuditError, match="schema_version must be integer 1"):
            module._load_baseline(path)


@pytest.mark.parametrize(
    "review_date",
    ["2026-1-2", "2026-01-02T00:00:00", "2026-W01-5", "2026-01-02Z"],
)
def test_baseline_review_date_requires_exact_calendar_date(review_date: str) -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "baseline.json"
        record = _record()
        record["review_date"] = review_date
        path.write_text(json.dumps(_baseline([record])), encoding="utf-8")

        with pytest.raises(module.AuditError, match="review_date must be YYYY-MM-DD"):
            module._load_baseline(path)


def test_no_findings_passes_offline() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([]),
            _report(_dep("Safe_Pkg", "1.2.3")),
            0,
        )
        assert rc == 0
        assert result["status"] == "pass"
        assert result["findings"] == []
        assert result["new_findings"] == []


def test_reviewed_exact_finding_is_allowed_and_normalized() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([_record(package="Demo_Pkg")]),
            _report(_dep("demo.pkg", "1.0", "PYSEC-TEST-1")),
            1,
        )
        assert rc == 0
        assert result["status"] == "pass"
        assert len(result["allowed_findings"]) == 1
        allowed = result["allowed_findings"][0]
        assert allowed["package"] == "demo-pkg"
        assert allowed["owner"] == "security-maintainer"
        assert allowed["reason"] == "Reviewed synthetic test record"
        assert allowed["review_date"] == "2026-12-28"


def test_unreviewed_new_finding_blocks() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([]),
            _report(_dep("demo-pkg", "1.0", "PYSEC-TEST-NEW")),
            1,
        )
        assert rc == 1
        assert result["status"] == "fail"
        assert len(result["new_findings"]) == 1


def test_package_or_version_mismatch_does_not_match_baseline() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([_record(package="demo-pkg", version="1.0")]),
            _report(_dep("other-pkg", "2.0", "PYSEC-TEST-1")),
            1,
        )
        assert rc == 1
        assert len(result["new_findings"]) == 1
        assert len(result["resolved_baseline_records"]) == 1


def test_version_mismatch_does_not_match_baseline() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([_record(version="1.0")]),
            _report(_dep("demo-pkg", "1.1", "PYSEC-TEST-1")),
            1,
        )
        assert rc == 1
        assert result["new_findings"][0]["version"] == "1.1"


def test_broken_tool_report_fails_closed() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([]),
            "not-json",
            1,
        )
        assert rc == 2
        assert result["status"] == "error"
        assert "unusable report" in result["error"]


def test_exit_report_mismatch_fails_closed() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(
            module,
            Path(td),
            _baseline([]),
            _report(_dep("demo-pkg", "1.0", "PYSEC-TEST-1")),
            0,
        )
        assert rc == 2
        assert result["status"] == "error"
        assert "exit/report mismatch" in result["error"]


def test_empty_package_report_fails_closed() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        rc, result = _run_case(module, Path(td), _baseline([]), _report(), 0)
        assert rc == 2
        assert result["status"] == "error"
        assert "zero collected packages" in result["error"]


def test_scope_is_part_of_baseline_identity() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        scope_paths = {}
        for scope in ("root-runtime", "root-dev", "meme-plugin-dev"):
            path = tmp / scope / "site-packages"
            path.mkdir(parents=True)
            scope_paths[scope] = path
        baseline_path = tmp / "baseline.json"
        json_out = tmp / "audit.json"
        text_out = tmp / "audit.txt"
        baseline_path.write_text(
            json.dumps(_baseline([_record(scope="root-runtime")])), encoding="utf-8"
        )
        safe_report = _report(_dep("safe-package", "1.0"))
        reports = [
            (0, safe_report),
            (1, _report(_dep("demo-pkg", "1.0", "PYSEC-TEST-1"))),
            (0, safe_report),
        ]
        with _fake_process(module, reports):
            rc = module.main(
                [
                    "--scope", f"root-runtime={scope_paths['root-runtime']}",
                    "--scope", f"root-dev={scope_paths['root-dev']}",
                    "--scope", f"meme-plugin-dev={scope_paths['meme-plugin-dev']}",
                    "--baseline", str(baseline_path),
                    "--json-out", str(json_out),
                    "--text-out", str(text_out),
                    "--pip-audit", "/isolated/pip-audit",
                ]
            )
        result = json.loads(json_out.read_text(encoding="utf-8"))
        assert rc == 1
        assert result["new_findings"][0]["scope"] == "root-dev"


def test_malformed_baseline_fails_closed_and_still_writes_artifacts() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        scope_paths = {}
        for scope in ("root-runtime", "root-dev", "meme-plugin-dev"):
            path = tmp / scope / "site-packages"
            path.mkdir(parents=True)
            scope_paths[scope] = path
        baseline_path = tmp / "baseline.json"
        json_out = tmp / "audit.json"
        text_out = tmp / "audit.txt"
        baseline_path.write_text("{broken", encoding="utf-8")
        rc = module.main(
            [
                "--scope", f"root-runtime={scope_paths['root-runtime']}",
                "--scope", f"root-dev={scope_paths['root-dev']}",
                "--scope", f"meme-plugin-dev={scope_paths['meme-plugin-dev']}",
                "--baseline", str(baseline_path),
                "--json-out", str(json_out),
                "--text-out", str(text_out),
                "--pip-audit", "/isolated/pip-audit",
            ]
        )
        result = json.loads(json_out.read_text(encoding="utf-8"))
        assert rc == 2
        assert result["status"] == "error"
        assert text_out.exists()


def test_missing_required_scope_fails_closed() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        package_dir = tmp / "site-packages"
        package_dir.mkdir()
        baseline_path = tmp / "baseline.json"
        json_out = tmp / "audit.json"
        text_out = tmp / "audit.txt"
        baseline_path.write_text(json.dumps(_baseline([])), encoding="utf-8")
        rc = module.main(
            [
                "--scope", f"root-runtime={package_dir}",
                "--baseline", str(baseline_path),
                "--json-out", str(json_out),
                "--text-out", str(text_out),
                "--pip-audit", "/isolated/pip-audit",
            ]
        )
        result = json.loads(json_out.read_text(encoding="utf-8"))
        assert rc == 2
        assert result["status"] == "error"
        assert "missing: meme-plugin-dev, root-dev" in result["error"]


@pytest.mark.parametrize("stage", ["version", "scope"])
def test_subprocess_timeout_writes_error_artifacts(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        scope_paths = {}
        for scope in ("root-runtime", "root-dev", "meme-plugin-dev"):
            path = tmp / scope / "site-packages"
            path.mkdir(parents=True)
            scope_paths[scope] = path
        baseline_path = tmp / "baseline.json"
        json_out = tmp / "audit.json"
        text_out = tmp / "audit.txt"
        baseline_path.write_text(json.dumps(_baseline([])), encoding="utf-8")
        seen_timeouts: list[float | None] = []

        def timeout_process(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            seen_timeouts.append(kwargs.get("timeout"))
            if command[-1] == "--version" and stage == "scope":
                return subprocess.CompletedProcess(command, 0, "pip-audit 2.10.1\n", "")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(module.subprocess, "run", timeout_process)
        rc = module.main(
            [
                "--scope", f"root-runtime={scope_paths['root-runtime']}",
                "--scope", f"root-dev={scope_paths['root-dev']}",
                "--scope", f"meme-plugin-dev={scope_paths['meme-plugin-dev']}",
                "--baseline", str(baseline_path),
                "--json-out", str(json_out),
                "--text-out", str(text_out),
                "--pip-audit", "/isolated/pip-audit",
            ]
        )

        result = json.loads(json_out.read_text(encoding="utf-8"))
        assert rc == 2
        assert seen_timeouts == [30] + ([180] if stage == "scope" else [])
        assert result["status"] == "error"
        expected = "scope 'root-runtime': pip-audit" if stage == "scope" else "pip-audit version check"
        assert f"{expected} timed out" in result["error"]
        assert text_out.exists()
        assert "timed out" in text_out.read_text(encoding="utf-8")


def test_wrong_auditor_version_fails_closed() -> None:
    module = _load_module()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        scope_paths = {}
        for scope in ("root-runtime", "root-dev", "meme-plugin-dev"):
            path = tmp / scope / "site-packages"
            path.mkdir(parents=True)
            scope_paths[scope] = path
        baseline_path = tmp / "baseline.json"
        json_out = tmp / "audit.json"
        text_out = tmp / "audit.txt"
        baseline_path.write_text(json.dumps(_baseline([])), encoding="utf-8")
        original = module._run_process
        module._run_process = lambda command, **_options: subprocess.CompletedProcess(
            command, 0, "pip-audit 2.9.0\n", ""
        )
        try:
            rc = module.main(
                [
                    "--scope", f"root-runtime={scope_paths['root-runtime']}",
                    "--scope", f"root-dev={scope_paths['root-dev']}",
                    "--scope", f"meme-plugin-dev={scope_paths['meme-plugin-dev']}",
                    "--baseline", str(baseline_path),
                    "--json-out", str(json_out),
                    "--text-out", str(text_out),
                    "--pip-audit", "/isolated/pip-audit",
                ]
            )
        finally:
            module._run_process = original
        result = json.loads(json_out.read_text(encoding="utf-8"))
        assert rc == 2
        assert result["status"] == "error"
        assert "expected 2.10.1, got 2.9.0" in result["error"]
