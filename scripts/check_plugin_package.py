#!/usr/bin/env python3
"""检查 Mohobot 插件包是否满足安装/加载校验与上架要求。

用法：
    python scripts/check_plugin_package.py PATH [--json] [--strict]

PATH 可以是插件目录，也可以是 release 压缩包（.zip）。规则以宿主代码为唯一来源：
清单字段、兼容性与归档限制来自 `mohobot.plugins.manifest` 与 `mohobot.plugins.installer`，
本脚本只补充静态检查（钩子声明、schema、文档、依赖、导入边界与密钥风险）。

分级：
    error  安装/加载会被拒绝，或命中安全红线（私钥、越界路径、符号链接、超限等）；
    warn   上架审核必须项或推荐项（README/LICENSE/测试/schema/依赖说明/导入边界等）。

退出码：0 通过；1 存在 error（--strict 下 warn 也算失败）；2 用法或环境错误。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ALLOWED_SCHEMA_TYPES = {"string", "text", "int", "float", "bool", "list", "object"}
HOOKS = (
    "on_message",
    "on_message_observed",
    "on_notice",
    "on_meta",
    "on_request",
    "on_perception",
    "on_tick",
)
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".ruff_cache"}
MAX_SCAN_BYTES = 5 * 1024 * 1024

_SECRET_PATTERNS = (
    (
        "secrets/private_key",
        re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----"),
        "文件包含私钥内容",
    ),
    (
        "secrets/github_token",
        re.compile(r"\b(?:ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})"),
        "文件包含 GitHub token",
    ),
    (
        "secrets/openai_key",
        re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
        "文件包含疑似 API key（sk-…）",
    ),
    (
        "secrets/aws_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "文件包含疑似 AWS access key",
    ),
)


@dataclass
class Finding:
    level: str  # "error" | "warn"
    code: str
    message: str


@dataclass
class Report:
    path: Path
    manifest: object | None = None
    sha256: str = ""
    root: Path | None = None
    findings: list[Finding] = field(default_factory=list)

    def add(self, level: str, code: str, message: str) -> None:
        self.findings.append(Finding(level, code, message))

    def errors(self) -> list[Finding]:
        return [item for item in self.findings if item.level == "error"]

    def warnings(self) -> list[Finding]:
        return [item for item in self.findings if item.level == "warn"]

    def ok(self, *, strict: bool = False) -> bool:
        if self.errors():
            return False
        return not (strict and self.warnings())


class HostRules:
    """宿主解析器与上限，避免在脚本里复制清单/归档规则。"""

    def __init__(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        if not (repo_root / "mohobot" / "plugins" / "manifest.py").is_file():
            raise RuntimeError(
                "未找到宿主代码：请在 Mohobot 主仓库内运行本脚本，"
                "或先检出主仓库（仓库根需包含 mohobot/plugins/manifest.py）"
            )
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        try:
            from mohobot.plugins.installer import (  # noqa: E402 - 延迟导入宿主
                MAX_ARCHIVE_BYTES,
                MAX_UNCOMPRESSED_BYTES,
                InstallError,
                extract_plugin_archive,
                sha256_file,
            )
            from mohobot.plugins.manifest import (  # noqa: E402
                ManifestError,
                check_compatibility,
                find_manifest,
                parse_manifest,
            )
        except ImportError as exc:  # pragma: no cover - 环境缺依赖时给出可读错误
            raise RuntimeError(
                f"导入宿主解析器失败：{exc}；请先安装依赖（pyyaml、packaging）"
            ) from exc
        self.repo_root = repo_root
        self.manifest_error = ManifestError
        self.install_error = InstallError
        self.parse_manifest = parse_manifest
        self.check_compatibility = check_compatibility
        self.find_manifest = find_manifest
        self.extract_plugin_archive = extract_plugin_archive
        self.sha256_file = sha256_file
        self.max_archive_bytes = MAX_ARCHIVE_BYTES
        self.max_uncompressed_bytes = MAX_UNCOMPRESSED_BYTES
        self.api_version = _read_module_const(repo_root / "mohobot" / "api" / "__init__.py", "api_version")
        self.mohobot_version = _read_module_const(repo_root / "mohobot" / "__init__.py", "__version__")


def _read_module_const(path: Path, name: str) -> object:
    """从来源文件读取顶层常量，避免为取版本号导入重依赖模块。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        return None
    return None


def _iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_file():
            yield path


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _check_secrets(report: Report, root: Path) -> None:
    for path in _iter_files(root):
        if path.name == ".env" or path.name.startswith(".env."):
            report.add("warn", "secrets/env_file", f"{path.relative_to(root)}：不应提交 .env 文件")
        if path.suffix.lower() == ".json" and re.search(r"(cookie|token|secret)", path.name, re.I):
            report.add(
                "warn",
                "secrets/credential_file",
                f"{path.relative_to(root)}：疑似凭据文件，不应随插件发布",
            )
        if path.suffix.lower() not in {".py", ".yml", ".yaml", ".json", ".txt", ".md", ".toml", ".cfg", ".ini"}:
            continue
        text = _read_text(path)
        if text is None:
            continue
        for code, pattern, message in _SECRET_PATTERNS:
            match = pattern.search(text)
            if match:
                line = text.count("\n", 0, match.start()) + 1
                report.add("error", code, f"{path.relative_to(root)}:{line} {message}")


def _check_imports(report: Report, root: Path) -> None:
    offenders: list[str] = []
    for path in _iter_files(root):
        if path.suffix != ".py":
            continue
        text = _read_text(path)
        if text is None:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            report.add("error", "code/syntax", f"{path.relative_to(root)}：Python 语法错误")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("mohobot") and not (
                        alias.name == "mohobot.api" or alias.name.startswith("mohobot.api.")
                    ):
                        offenders.append(f"{path.relative_to(root)} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module.startswith("mohobot") and not (
                    module == "mohobot.api" or module.startswith("mohobot.api.")
                ):
                    offenders.append(f"{path.relative_to(root)} from {module}")
    for item in offenders:
        report.add("warn", "imports/internal", f"{item}：外置插件应只导入 mohobot.api")


def _plugin_class(tree: ast.Module) -> ast.ClassDef | None:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Plugin":
            return node
    return None


def _check_hooks(report: Report, root: Path, manifest, host: HostRules) -> None:
    entry = (root / manifest.entry).resolve()
    if root not in entry.parents and entry != root:
        report.add("error", "entry/outside", f"入口 {manifest.entry} 越出插件包根")
        return
    text = _read_text(entry)
    if text is None:
        report.add("error", "entry/unreadable", f"无法读取入口文件 {manifest.entry}")
        return
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        report.add("error", "code/syntax", f"入口 {manifest.entry} 语法错误：{exc}")
        return
    plugin_class = _plugin_class(tree)
    if plugin_class is None:
        report.add("error", "hooks/class_missing", f"入口 {manifest.entry} 缺少顶层 class Plugin")
        return
    for item in plugin_class.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = item.name
        is_async = isinstance(item, ast.AsyncFunctionDef)
        if name in HOOKS and not is_async:
            report.add("error", "hooks/not_async", f"{name} 必须声明为 async def")
        elif name == "on_config_update" and is_async:
            report.add("error", "hooks/config_update_async", "on_config_update 必须是同步函数")
    has_tick = any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "on_tick"
        for item in plugin_class.body
    )
    for item in plugin_class.body:
        targets = []
        if isinstance(item, ast.Assign):
            targets = item.targets
            value = item.value
        elif isinstance(item, ast.AnnAssign) and item.target is not None and item.value is not None:
            targets = [item.target]
            value = item.value
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "interval_sec" for t in targets):
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, (int, float)) and not isinstance(
            value.value, bool
        ):
            if value.value <= 0:
                report.add("error", "hooks/interval_invalid", "interval_sec 必须是正数")
        elif has_tick:
            report.add(
                "warn",
                "hooks/interval_unchecked",
                "interval_sec 不是字面量，无法静态校验；请在运行期确认它为正数",
            )


def _check_schema(report: Report, root: Path) -> None:
    path = root / "_conf_schema.json"
    if not path.is_file():
        return
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report.add(
            "warn",
            "schema/invalid_json",
            f"_conf_schema.json 无法解析（{exc}）；宿主会降级为无配置，面板不显示表单",
        )
        return
    if not isinstance(schema, dict):
        report.add("warn", "schema/root", "_conf_schema.json 根节点必须是对象")
        return

    def walk(items: dict, prefix: str) -> None:
        for key, spec in items.items():
            where = f"{prefix}{key}"
            if not isinstance(spec, dict):
                report.add("warn", "schema/field", f"{where}：字段定义必须是对象")
                continue
            stype = spec.get("type", "string")
            if stype not in ALLOWED_SCHEMA_TYPES:
                report.add(
                    "warn",
                    "schema/type",
                    f"{where}：type={stype!r} 不在 {sorted(ALLOWED_SCHEMA_TYPES)}；宿主会按字符串处理",
                )
                continue
            if stype == "object":
                children = spec.get("items")
                if not isinstance(children, dict):
                    report.add("warn", "schema/object_items", f"{where}：object 需要 items 对象")
                else:
                    walk(children, f"{where}.")
                continue
            if "default" in spec:
                default = spec["default"]
                ok = (
                    (stype in {"string", "text"} and isinstance(default, str))
                    or (stype == "int" and isinstance(default, int) and not isinstance(default, bool))
                    or (stype == "float" and isinstance(default, (int, float)) and not isinstance(default, bool))
                    or (stype == "bool" and isinstance(default, bool))
                    or (stype == "list" and isinstance(default, list))
                )
                if not ok:
                    report.add("warn", "schema/default", f"{where}：default 与 type={stype} 不匹配")

    walk(schema, "")


def _check_package_contents(report: Report, root: Path, manifest, *, archive: bool) -> None:
    if not (root / "README.md").is_file():
        report.add("warn", "docs/readme", "缺少 README.md：上架审核要求安装/配置/命令/数据路径/权限说明")
    if not (root / "LICENSE").is_file():
        report.add("warn", "docs/license", "缺少 LICENSE 文件：上架审核要求许可证与清单声明一致")
    tests = root / "tests"
    if not tests.is_dir() or not any(tests.rglob("test_*.py")):
        report.add("warn", "tests/missing", "缺少可离线运行的 tests/test_*.py：上架审核要求补测试")
    if (root / "requirements.txt").is_file():
        report.add(
            "warn",
            "deps/requirements",
            "存在 requirements.txt：宿主不会自动安装依赖，README 需说明安装与可选降级方式",
        )
    if manifest.logo and not (root / manifest.logo).is_file():
        report.add("warn", "manifest/logo_missing", f"清单声明 logo={manifest.logo} 但文件不存在")
    repo_dir = manifest.repo.rstrip("/").rsplit("/", 1)[-1]
    if repo_dir != f"mohobot-plugin-{manifest.name}":
        report.add(
            "warn",
            "manifest/repo_naming",
            f"仓库名 {repo_dir} 不符合约定 mohobot-plugin-{manifest.name}",
        )
    source_dir = root.name if not archive else ""
    if source_dir and source_dir not in {manifest.name, f"mohobot-plugin-{manifest.name}"}:
        report.add(
            "warn",
            "layout/dir_name",
            f"目录名 {source_dir} 与插件名 {manifest.name} 不一致；安装目录名以清单 name 为准",
        )
    if not archive and any(path.is_symlink() for path in _iter_files(root)):
        report.add("warn", "layout/symlink", "包内存在符号链接：压缩包安装会拒绝符号链接，发布资产不应包含")


def _check_manifest(report: Report, host: HostRules, manifest) -> None:
    try:
        host.check_compatibility(
            manifest, api_version=host.api_version, mohobot_version=host.mohobot_version
        )
    except host.manifest_error as exc:
        report.add("error", "manifest/incompatible", str(exc))


def check_package(path: str | Path, *, strict: bool = False) -> Report:
    """检查插件目录或 release 压缩包，返回分级结果。"""
    package = Path(path).expanduser().resolve()
    report = Report(path=package)
    host = HostRules()
    if not package.exists():
        report.add("error", "path/missing", f"路径不存在：{package}")
        return report

    if package.is_dir():
        _check_loaded(report, host, package, archive=False)
        return report

    if package.suffix.lower() != ".zip":
        report.add("error", "path/type", "只支持插件目录或 release .zip 压缩包")
        return report
    if package.stat().st_size > host.max_archive_bytes:
        report.add(
            "error",
            "archive/too_large",
            f"压缩包 {package.stat().st_size} 字节超过上限 {host.max_archive_bytes}",
        )
        return report
    report.sha256 = host.sha256_file(package)
    with tempfile.TemporaryDirectory(prefix="mohobot-plugin-check-") as temp:
        staging = Path(temp)
        try:
            manifest, root = host.extract_plugin_archive(package, staging)
        except host.install_error as exc:
            report.add("error", "archive/invalid", str(exc))
            return report
        report.manifest = manifest
        report.root = root
        _check_loaded(report, host, root, archive=True, manifest=manifest)
    return report


def _check_loaded(report: Report, host: HostRules, root: Path, *, archive: bool, manifest=None) -> None:
    if manifest is None:
        manifest_path = host.find_manifest(root)
        if manifest_path is None:
            report.add("error", "manifest/missing", "插件包根缺少 metadata.yaml（或 .yml）")
            return
        try:
            manifest = host.parse_manifest(manifest_path)
        except host.manifest_error as exc:
            report.add("error", "manifest/invalid", str(exc))
            return
        report.manifest = manifest
        report.root = root
    _check_manifest(report, host, manifest)
    _check_hooks(report, root, manifest, host)
    _check_schema(report, root)
    _check_package_contents(report, root, manifest, archive=archive)
    _check_imports(report, root)
    _check_secrets(report, root)


def format_report(report: Report, *, strict: bool = False) -> str:
    lines = [f"[mohobot 插件包检查] {report.path}"]
    manifest = report.manifest
    if manifest is not None:
        lines.append(
            f"清单: name={manifest.name} author={manifest.author} version={manifest.version} "
            f"api_version={manifest.api_version} entry={manifest.entry}"
        )
    if report.sha256:
        lines.append(f"SHA256: {report.sha256}")
    warnings = report.warnings()
    errors = report.errors()
    if warnings:
        lines.append("")
        lines.append(f"警告（{len(warnings)} 条，上架审核必须项/推荐项）：")
        lines.extend(f"  [warn] {item.code}: {item.message}" for item in warnings)
    if errors:
        lines.append("")
        lines.append(f"错误（{len(errors)} 条，安装/加载会被拒绝或命中安全红线）：")
        lines.extend(f"  [error] {item.code}: {item.message}" for item in errors)
    lines.append("")
    if report.ok(strict=strict):
        suffix = "；--strict 下警告视为失败" if strict and warnings else ""
        lines.append(f"结论: 通过（{len(warnings)} 条警告{suffix}）")
    else:
        reasons = []
        if errors:
            reasons.append(f"{len(errors)} 条错误")
        if strict and warnings:
            reasons.append(f"{len(warnings)} 条警告（--strict）")
        lines.append("结论: 未通过（" + "，".join(reasons) + "）")
    return "\n".join(lines)


def report_as_dict(report: Report, *, strict: bool = False) -> dict:
    manifest = report.manifest
    return {
        "ok": report.ok(strict=strict),
        "path": str(report.path),
        "root": str(report.root) if report.root else "",
        "sha256": report.sha256,
        "manifest": (
            {
                "name": manifest.name,
                "author": manifest.author,
                "version": manifest.version,
                "api_version": manifest.api_version,
                "entry": manifest.entry,
            }
            if manifest is not None
            else None
        ),
        "findings": [
            {"level": item.level, "code": item.code, "message": item.message}
            for item in report.findings
        ],
        "counts": {"error": len(report.errors()), "warn": len(report.warnings())},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="检查 Mohobot 插件目录或 release 压缩包（规则复用宿主解析器）",
    )
    parser.add_argument("path", help="插件目录或 .zip 压缩包")
    parser.add_argument("--json", action="store_true", help="输出 JSON，便于 CI 处理")
    parser.add_argument("--strict", action="store_true", help="把 warn 也视为失败")
    args = parser.parse_args(argv)
    try:
        report = check_package(args.path, strict=args.strict)
    except RuntimeError as exc:
        print(f"check_plugin_package: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report_as_dict(report, strict=args.strict), ensure_ascii=False, indent=2))
    else:
        print(format_report(report, strict=args.strict))
    return 0 if report.ok(strict=args.strict) else 1


if __name__ == "__main__":
    sys.exit(main())
