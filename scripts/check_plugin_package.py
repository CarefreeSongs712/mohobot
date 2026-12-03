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
           目录名与仓库约定不一致的提示（layout/dir_name）只在本地检出/自动归档目录出现，
           不影响安装（安装目录以清单 name 为准），因此 --strict 不据此阻断。

退出码：0 通过；1 存在 error（--strict 下 warn 也算失败，layout/dir_name 豁免）；2 用法或环境错误。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tempfile
import zipfile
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
# 不扫描内容的二进制/媒体/归档后缀；其余文件按文本扫描（含 .pem/.key/.sh 等容易漏掉的凭据载体）。
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svgz",
    ".zip", ".gz", ".tar", ".tgz", ".bz2", ".xz", ".7z", ".whl", ".egg",
    ".so", ".pyd", ".dll", ".exe", ".bin", ".pyc", ".pyo", ".class", ".jar",
    ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".wav", ".ogg", ".flac", ".webm", ".avi", ".mov",
    ".db", ".sqlite", ".sqlite3", ".pkl", ".pt", ".onnx",
}
MAX_SCAN_BYTES = 5 * 1024 * 1024
# --strict 只对「需要作者修复的上架项」生效；目录名只是本地检出形态，不影响安装。
STRICT_EXEMPT_CODES = {"layout/dir_name"}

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
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
        "文件包含疑似 API key（sk-…）",
    ),
    (
        "secrets/aws_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "文件包含疑似 AWS access key",
    ),
)

# 文档/示例里常见的占位符；命中时降级为 warn，避免 README 说明格式就阻断发布。
_PLACEHOLDER_RE = re.compile(
    r"(x{8,}|X{8,}|\*{8,}|\.{4,}|example|placeholder|dummy|fake|redacted|"
    r"your[_-]?(?:key|token|secret)|<[^>]{1,40}>|…|\bTODO\b)",
    re.IGNORECASE,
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
    archive: bool = False
    findings: list[Finding] = field(default_factory=list)

    def add(self, level: str, code: str, message: str) -> None:
        self.findings.append(Finding(level, code, message))

    def errors(self) -> list[Finding]:
        return [item for item in self.findings if item.level == "error"]

    def warnings(self) -> list[Finding]:
        return [item for item in self.findings if item.level == "warn"]

    def strict_warnings(self) -> list[Finding]:
        return [item for item in self.warnings() if item.code not in STRICT_EXEMPT_CODES]

    def ok(self, *, strict: bool = False) -> bool:
        if self.errors():
            return False
        return not (strict and self.strict_warnings())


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


def _has_symlink(root: Path) -> bool:
    # rglob yields a symlinked directory itself but does not recurse into its
    # target; inspect every path instead of relying on the file-only iterator.
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if path.is_symlink():
            return True
    return False


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _line_at(text: str, position: int) -> str:
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return text[start:] if end == -1 else text[start:end]


def _check_secrets(report: Report, root: Path) -> None:
    for path in _iter_files(root):
        relative = path.relative_to(root)
        if path.name == ".env" or path.name.startswith(".env."):
            report.add("warn", "secrets/env_file", f"{relative}：不应提交 .env 文件")
        if path.suffix.lower() == ".json" and re.search(r"(cookie|token|secret)", path.name, re.I):
            report.add(
                "warn",
                "secrets/credential_file",
                f"{relative}：疑似凭据文件，不应随插件发布",
            )
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        text = _read_text(path)
        if text is None:
            report.add(
                "warn",
                "secrets/scan_skipped",
                f"{relative}：无法完整读取文本，密钥扫描未完成；请人工检查",
            )
            continue
        for code, pattern, message in _SECRET_PATTERNS:
            for match in pattern.finditer(text):
                line = _line_at(text, match.start())
                line_number = text.count("\n", 0, match.start()) + 1
                if _PLACEHOLDER_RE.search(line):
                    report.add(
                        "warn",
                        f"{code}/placeholder",
                        f"{relative}:{line_number} 疑似占位符而非真实凭据；发布前确认",
                    )
                else:
                    report.add("error", code, f"{relative}:{line_number} {message}")


def _check_imports(report: Report, root: Path, skip_paths: set[Path]) -> None:
    offenders: list[str] = []
    for path in _iter_files(root):
        if path.suffix != ".py":
            continue
        text = _read_text(path)
        if text is None:
            report.add(
                "warn",
                "code/scan_skipped",
                f"{path.relative_to(root)}：无法完整读取 Python 文件，静态语法与导入检查未完成",
            )
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            if path.resolve() in skip_paths:
                continue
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


def _collect_classes(tree: ast.Module) -> dict[str, ast.ClassDef]:
    classes: dict[str, ast.ClassDef] = {}

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                classes[node.name] = node
            elif isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
                visit(node.body if node.test.value else node.orelse)

    visit(tree.body)
    return classes


def _hook_sources(plugin_class: ast.ClassDef, classes: dict[str, ast.ClassDef]):
    """收集 Plugin 及其可静态解析基类中的钩子定义，返回 (定义表, 未解析基类)。"""
    found: dict[str, ast.AST] = {}
    unresolved: set[str] = set()
    seen: set[str] = set()

    def visit(class_def: ast.ClassDef) -> None:
        if class_def.name in seen:
            return
        seen.add(class_def.name)
        for item in class_def.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name not in found:
                found[item.name] = item
        for base in class_def.bases:
            if isinstance(base, ast.Name) and base.id in classes:
                visit(classes[base.id])
            elif isinstance(base, ast.Name) and base.id in {"object"}:
                continue
            else:
                unresolved.add(ast.unparse(base) if hasattr(ast, "unparse") else "<base>")

    visit(plugin_class)
    return found, unresolved


def _assignment_value(class_def: ast.ClassDef, name: str) -> ast.AST | None:
    for item in reversed(class_def.body):
        if isinstance(item, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == name for target in item.targets):
                return item.value
        elif isinstance(item, ast.AnnAssign):
            if isinstance(item.target, ast.Name) and item.target.id == name and item.value is not None:
                return item.value
    return None


_UNSET = object()


def _interval_source(plugin_class: ast.ClassDef, classes: dict[str, ast.ClassDef]):
    current = plugin_class
    seen: set[str] = set()
    while current.name not in seen:
        seen.add(current.name)
        value = _assignment_value(current, "interval_sec")
        if value is not None:
            return value
        if not current.bases:
            return None
        if len(current.bases) != 1 or not isinstance(current.bases[0], ast.Name):
            break
        base = current.bases[0].id
        if base == "object":
            return None
        if base not in classes:
            break
        current = classes[base]
    return _UNSET


def _check_hooks(report: Report, root: Path, manifest) -> set[Path]:
    """校验入口类与钩子声明；返回解析失败的入口路径，供导入扫描去重。"""
    entry = (root / manifest.entry).resolve()
    if root not in entry.parents and entry != root:
        report.add("error", "entry/outside", f"入口 {manifest.entry} 越出插件包根")
        return set()
    text = _read_text(entry)
    if text is None:
        report.add("error", "entry/unreadable", f"无法读取入口文件 {manifest.entry}")
        return set()
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        report.add("error", "code/syntax", f"入口 {manifest.entry} 语法错误：{exc}")
        return {entry}

    classes = _collect_classes(tree)
    plugin_class = classes.get("Plugin")
    if plugin_class is None:
        report.add(
            "error",
            "hooks/class_missing",
            f"入口 {manifest.entry} 缺少可静态识别的模块级 class Plugin",
        )
        return set()

    found, unresolved = _hook_sources(plugin_class, classes)
    for hook_name in HOOKS:
        node = found.get(hook_name)
        if node is not None and not isinstance(node, ast.AsyncFunctionDef):
            report.add("error", "hooks/not_async", f"{hook_name} 必须声明为 async def")
    updater = found.get("on_config_update")
    if isinstance(updater, ast.AsyncFunctionDef):
        report.add("error", "hooks/config_update_async", "on_config_update 必须是同步函数")
    if unresolved:
        report.add(
            "warn",
            "hooks/base_unchecked",
            f"Plugin 的基类 {sorted(unresolved)} 无法静态解析，钩子声明需人工确认",
        )

    if "on_tick" in found:
        interval_value = _interval_source(plugin_class, classes)
        literal = _UNSET
        if isinstance(interval_value, ast.AST):
            try:
                literal = ast.literal_eval(interval_value)
            except (ValueError, SyntaxError):
                pass
        if interval_value is not None and literal is _UNSET:
            report.add(
                "warn",
                "hooks/interval_unchecked",
                "无法静态校验 interval_sec；请在运行期确认它为正数",
            )
        elif interval_value is not None and literal is not None:
            try:
                invalid = float(literal) <= 0
            except (TypeError, ValueError, OverflowError):
                invalid = True
            if invalid:
                report.add("error", "hooks/interval_invalid", "interval_sec 必须是正数")
    return set()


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
            if not isinstance(stype, str) or stype not in ALLOWED_SCHEMA_TYPES:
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


def _check_package_contents(report: Report, root: Path, manifest, host: HostRules, *, archive: bool) -> None:
    if not archive:
        total = 0
        for path in _iter_files(root):
            try:
                total += path.stat().st_size
            except OSError:
                continue
        if total > host.max_uncompressed_bytes:
            report.add(
                "error",
                "archive/uncompressed_too_large",
                f"目录内容合计约 {total / 1024 / 1024:.1f} MiB，超过解压上限 "
                f"{host.max_uncompressed_bytes // 1024 // 1024} MiB；打包后会被宿主拒绝",
            )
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
            f"目录名 {source_dir} 与插件名 {manifest.name} 不一致；安装目录名以清单 name 为准，"
            "本地检出/自动归档目录属预期情况",
        )
    if not archive and _has_symlink(root):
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
    report.archive = True
    with tempfile.TemporaryDirectory(prefix="mohobot-plugin-check-") as temp:
        staging = Path(temp)
        try:
            manifest, root = host.extract_plugin_archive(package, staging)
        except host.install_error as exc:
            report.add("error", "archive/invalid", str(exc))
            return report
        except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
            report.add("error", "archive/invalid", f"无法解压插件包（不是有效 zip 或已损坏）：{exc}")
            return report
        except OSError as exc:
            report.add("error", "archive/invalid", f"无法读取插件包：{exc}")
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
    syntax_failures = _check_hooks(report, root, manifest)
    _check_schema(report, root)
    _check_package_contents(report, root, manifest, host, archive=archive)
    _check_imports(report, root, skip_paths=syntax_failures)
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
    strict_warnings = report.strict_warnings()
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
        suffix = ""
        if warnings:
            suffix = "；--strict 下警告视为失败（目录名提示除外）" if strict else ""
        lines.append(f"结论: 通过（{len(warnings)} 条警告{suffix}）")
    else:
        reasons = []
        if errors:
            reasons.append(f"{len(errors)} 条错误")
        if strict and strict_warnings:
            reasons.append(f"{len(strict_warnings)} 条警告（--strict）")
        lines.append("结论: 未通过（" + "，".join(reasons) + "）")
    return "\n".join(lines)


def report_as_dict(report: Report, *, strict: bool = False) -> dict:
    manifest = report.manifest
    return {
        "ok": report.ok(strict=strict),
        "strict_ok": report.ok(strict=True),
        "path": str(report.path),
        "root": "" if report.archive else (str(report.root) if report.root else ""),
        "archive": report.archive,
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
    parser.add_argument("--strict", action="store_true", help="把 warn 也视为失败（目录名提示除外）")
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
