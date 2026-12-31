#!/usr/bin/env python3
"""Fail-closed pip-audit reconciliation for resolved CI environments.

The workflow owns environment creation and dependency installation. This helper
only audits already-resolved package directories with an isolated, pinned
pip-audit executable, then reconciles findings against a reviewed baseline.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

PINNED_PIP_AUDIT_VERSION = "2.10.1"
VERSION_TIMEOUT_SECONDS = 30
SCOPE_TIMEOUT_SECONDS = 180
BASELINE_SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1
REQUIRED_SCOPES = {"root-runtime", "root-dev", "meme-plugin-dev"}


class AuditError(RuntimeError):
    """Raised when the audit cannot produce a trustworthy result."""


def _normalize_package(name: str) -> str:
    normalized = re.sub(r"[-_.]+", "-", name).lower().strip("-")
    if not normalized:
        raise AuditError("package name normalizes to an empty value")
    return normalized


def _finding_key(record: dict[str, str]) -> tuple[str, str, str, str]:
    return (
        record["scope"],
        record["package"],
        record["version"],
        record["vulnerability_id"],
    )


def _parse_scope_specs(values: list[str]) -> dict[str, list[Path]]:
    scopes: dict[str, list[Path]] = {}
    for value in values:
        if "=" not in value:
            raise AuditError(f"invalid --scope {value!r}; expected NAME=PATH")
        name, raw_path = value.split("=", 1)
        name = name.strip()
        raw_path = raw_path.strip()
        if not name or not raw_path:
            raise AuditError(f"invalid --scope {value!r}; NAME and PATH are required")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            raise AuditError(f"invalid scope name {name!r}")
        path = Path(raw_path).resolve()
        if not path.is_dir():
            raise AuditError(f"scope {name!r} path is not a directory: {path}")
        scopes.setdefault(name, []).append(path)
    if not scopes:
        raise AuditError("at least one --scope NAME=PATH is required")
    actual_scopes = set(scopes)
    if actual_scopes != REQUIRED_SCOPES:
        missing = sorted(REQUIRED_SCOPES - actual_scopes)
        unexpected = sorted(actual_scopes - REQUIRED_SCOPES)
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected: {', '.join(unexpected)}")
        raise AuditError(
            "audit scopes must be exactly root-runtime, root-dev, meme-plugin-dev ("
            + "; ".join(details)
            + ")"
        )
    return scopes


def _load_baseline(path: Path) -> list[dict[str, str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AuditError(f"baseline does not exist: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError(f"cannot parse baseline {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise AuditError("baseline root must be a JSON object")
    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != BASELINE_SCHEMA_VERSION:
        raise AuditError(
            f"baseline schema_version must be integer {BASELINE_SCHEMA_VERSION}"
        )
    records = raw.get("records")
    if not isinstance(records, list):
        raise AuditError("baseline records must be a JSON array")

    required = {
        "scope",
        "package",
        "version",
        "vulnerability_id",
        "owner",
        "reason",
        "review_date",
    }
    parsed: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise AuditError(f"baseline record {index} must be an object")
        missing = required - record.keys()
        if missing:
            raise AuditError(
                f"baseline record {index} missing fields: {', '.join(sorted(missing))}"
            )
        item: dict[str, str] = {}
        for field in required:
            value = record[field]
            if not isinstance(value, str) or not value.strip():
                raise AuditError(
                    f"baseline record {index} field {field!r} must be non-empty text"
                )
            item[field] = value.strip()
        item["package"] = _normalize_package(item["package"])
        review_date = item["review_date"]
        try:
            parsed_review_date = date.fromisoformat(review_date)
        except ValueError as exc:
            raise AuditError(
                f"baseline record {index} review_date must be YYYY-MM-DD"
            ) from exc
        if parsed_review_date.isoformat() != review_date:
            raise AuditError(
                f"baseline record {index} review_date must be YYYY-MM-DD"
            )
        key = _finding_key(item)
        if key in seen:
            raise AuditError(
                "duplicate baseline record for "
                f"{item['scope']}:{item['package']}=={item['version']}:{item['vulnerability_id']}"
            )
        seen.add(key)
        parsed.append(item)
    return parsed


def _run_process(
    command: list[str], *, timeout: int, label: str,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AuditError(f"{label} timed out after {timeout} seconds") from exc
    except OSError as exc:
        raise AuditError(f"cannot execute {command[0]!r}: {exc}") from exc


def _verify_auditor(executable: str) -> None:
    result = _run_process(
        [executable, "--version"], timeout=VERSION_TIMEOUT_SECONDS, label="pip-audit version check",
    )
    if result.returncode != 0:
        raise AuditError(
            f"pip-audit version check failed with exit code {result.returncode}"
        )
    output = (result.stdout + "\n" + result.stderr).strip()
    match = re.search(r"\bpip-audit\s+([0-9]+(?:\.[0-9]+)+)\b", output)
    if not match:
        raise AuditError("pip-audit --version returned an unrecognized result")
    actual = match.group(1)
    if actual != PINNED_PIP_AUDIT_VERSION:
        raise AuditError(
            f"pip-audit version mismatch: expected {PINNED_PIP_AUDIT_VERSION}, got {actual}"
        )


def _parse_auditor_report(scope: str, stdout: str) -> tuple[list[dict[str, str]], int]:
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AuditError(f"scope {scope!r}: pip-audit did not emit valid JSON") from exc
    if not isinstance(report, dict):
        raise AuditError(f"scope {scope!r}: pip-audit JSON root must be an object")
    dependencies = report.get("dependencies")
    if not isinstance(dependencies, list):
        raise AuditError(f"scope {scope!r}: pip-audit JSON lacks dependencies array")

    findings: dict[tuple[str, str, str, str], dict[str, str]] = {}
    for dep_index, dep in enumerate(dependencies):
        if not isinstance(dep, dict):
            raise AuditError(
                f"scope {scope!r}: dependency {dep_index} must be an object"
            )
        if "skip_reason" in dep:
            raise AuditError(
                f"scope {scope!r}: dependency collection skipped {dep.get('name', '<unknown>')}"
            )
        name = dep.get("name")
        version = dep.get("version")
        vulns = dep.get("vulns")
        if not isinstance(name, str) or not name.strip():
            raise AuditError(f"scope {scope!r}: dependency {dep_index} has invalid name")
        if not isinstance(version, str) or not version.strip():
            raise AuditError(
                f"scope {scope!r}: dependency {dep_index} has invalid installed version"
            )
        if not isinstance(vulns, list):
            raise AuditError(
                f"scope {scope!r}: dependency {dep_index} has invalid vulns array"
            )
        package = _normalize_package(name)
        for vuln_index, vuln in enumerate(vulns):
            if not isinstance(vuln, dict):
                raise AuditError(
                    f"scope {scope!r}: vulnerability {dep_index}:{vuln_index} must be an object"
                )
            vuln_id = vuln.get("id")
            if not isinstance(vuln_id, str) or not vuln_id.strip():
                raise AuditError(
                    f"scope {scope!r}: vulnerability {dep_index}:{vuln_index} has invalid id"
                )
            record = {
                "scope": scope,
                "package": package,
                "version": version.strip(),
                "vulnerability_id": vuln_id.strip(),
            }
            findings[_finding_key(record)] = record
    return sorted(findings.values(), key=_finding_key), len(dependencies)


def _audit_scope(
    executable: str, scope: str, paths: list[Path]
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    command = [
        executable,
        "--strict",
        "--format",
        "json",
        "--desc",
        "off",
        "--aliases",
        "off",
        "--progress-spinner",
        "off",
    ]
    for path in paths:
        command.extend(["--path", str(path)])
    result = _run_process(command, timeout=SCOPE_TIMEOUT_SECONDS, label=f"scope {scope!r}: pip-audit")

    try:
        findings, package_count = _parse_auditor_report(scope, result.stdout)
    except AuditError:
        raise AuditError(
            f"scope {scope!r}: pip-audit failed or emitted an unusable report "
            f"(exit code {result.returncode})"
        ) from None

    finding_count = len(findings)
    if package_count == 0:
        raise AuditError(f"scope {scope!r}: pip-audit reported zero collected packages")
    if result.returncode == 0 and finding_count != 0:
        raise AuditError(
            f"scope {scope!r}: pip-audit exit/report mismatch: exit 0 with findings"
        )
    if result.returncode == 1 and finding_count == 0:
        raise AuditError(
            f"scope {scope!r}: pip-audit exit/report mismatch: exit 1 without findings"
        )
    if result.returncode not in (0, 1):
        raise AuditError(
            f"scope {scope!r}: pip-audit failed with exit code {result.returncode}"
        )

    metadata = {
        "paths": [str(path) for path in paths],
        "auditor_exit_code": result.returncode,
        "package_count": package_count,
        "finding_count": finding_count,
    }
    return findings, metadata


def _reconcile(
    findings: list[dict[str, str]], baseline: list[dict[str, str]]
) -> dict[str, Any]:
    current_by_key = {_finding_key(item): item for item in findings}
    baseline_by_key = {_finding_key(item): item for item in baseline}
    current_keys = set(current_by_key)
    baseline_keys = set(baseline_by_key)

    allowed_keys = current_keys & baseline_keys
    new_keys = current_keys - baseline_keys
    stale_keys = baseline_keys - current_keys

    def current_with_disposition(
        keys: set[tuple[str, str, str, str]], disposition: str
    ) -> list[dict[str, str]]:
        rows = []
        for key in sorted(keys):
            row = dict(current_by_key[key])
            row["disposition"] = disposition
            rows.append(row)
        return rows

    allowed = []
    for key in sorted(allowed_keys):
        row = dict(current_by_key[key])
        reviewed = baseline_by_key[key]
        row.update(
            {
                "disposition": "baseline-reviewed",
                "owner": reviewed["owner"],
                "reason": reviewed["reason"],
                "review_date": reviewed["review_date"],
            }
        )
        allowed.append(row)

    return {
        "status": "fail" if new_keys else "pass",
        "allowed_findings": allowed,
        "new_findings": current_with_disposition(new_keys, "unreviewed"),
        "resolved_baseline_records": [baseline_by_key[key] for key in sorted(stale_keys)],
    }


def _write_reports(
    json_path: Path,
    text_path: Path,
    *,
    scopes: dict[str, dict[str, Any]],
    findings: list[dict[str, str]],
    baseline: list[dict[str, str]],
    reconciliation: dict[str, Any] | None,
    error: str | None,
) -> None:
    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    status = "error" if error else reconciliation["status"] if reconciliation else "error"
    payload: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": generated_at,
        "pip_audit_version": PINNED_PIP_AUDIT_VERSION,
        "status": status,
        "scopes": scopes,
        "findings": findings,
        "baseline_record_count": len(baseline),
    }
    if reconciliation is not None:
        payload.update(reconciliation)
    if error:
        payload["error"] = error

    json_path.parent.mkdir(parents=True, exist_ok=True)
    text_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    lines = [
        "Mohobot dependency audit",
        f"Status: {status.upper()}",
        f"pip-audit: {PINNED_PIP_AUDIT_VERSION}",
        "",
    ]
    if error:
        lines.extend([f"Audit error: {error}", ""])
    for scope, meta in sorted(scopes.items()):
        lines.append(
            f"{scope}: {meta['package_count']} packages, "
            f"{meta['finding_count']} findings, auditor exit {meta['auditor_exit_code']}"
        )
    if scopes:
        lines.append("")
    if reconciliation is not None:
        allowed = reconciliation["allowed_findings"]
        new = reconciliation["new_findings"]
        stale = reconciliation["resolved_baseline_records"]
        lines.append(f"Baseline-reviewed current findings: {len(allowed)}")
        for row in allowed:
            lines.append(
                f"  ALLOWED {row['scope']} {row['package']}=={row['version']} "
                f"{row['vulnerability_id']} (owner={row['owner']}; "
                f"reviewed={row['review_date']}; reason={row['reason']})"
            )
        lines.append(f"Unreviewed/new findings: {len(new)}")
        for row in new:
            lines.append(
                f"  BLOCK {row['scope']} {row['package']}=={row['version']} {row['vulnerability_id']}"
            )
        lines.append(f"Baseline records no longer present: {len(stale)}")
        for row in stale:
            lines.append(
                f"  RESOLVED? {row['scope']} {row['package']}=={row['version']} {row['vulnerability_id']}"
            )
    text_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="resolved package directory to audit; repeat NAME for multiple --path values",
    )
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--json-out", type=Path, required=True)
    parser.add_argument("--text-out", type=Path, required=True)
    parser.add_argument(
        "--pip-audit",
        default="pip-audit",
        help=f"pip-audit executable; must report version {PINNED_PIP_AUDIT_VERSION}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    scopes_meta: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, str]] = []
    baseline: list[dict[str, str]] = []
    reconciliation: dict[str, Any] | None = None
    error: str | None = None

    try:
        scopes = _parse_scope_specs(args.scope)
        baseline = _load_baseline(args.baseline)
        _verify_auditor(args.pip_audit)
        for scope, paths in scopes.items():
            scope_findings, metadata = _audit_scope(args.pip_audit, scope, paths)
            scopes_meta[scope] = metadata
            findings.extend(scope_findings)
        findings = sorted(
            {_finding_key(item): item for item in findings}.values(), key=_finding_key
        )
        reconciliation = _reconcile(findings, baseline)
    except AuditError as exc:
        error = str(exc)

    _write_reports(
        args.json_out,
        args.text_out,
        scopes=scopes_meta,
        findings=findings,
        baseline=baseline,
        reconciliation=reconciliation,
        error=error,
    )
    if error:
        print(f"dependency audit error: {error}", file=sys.stderr)
        return 2
    if reconciliation and reconciliation["status"] == "fail":
        print(
            f"dependency audit found {len(reconciliation['new_findings'])} unreviewed finding(s)",
            file=sys.stderr,
        )
        return 1
    print("dependency audit passed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
