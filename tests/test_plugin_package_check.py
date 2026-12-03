"""`scripts/check_plugin_package.py` 的离线回归。

全部使用临时目录与合成包，不联网、不写仓库 data 目录、不启动真实插件。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_plugin_package.py"
PYTHON = sys.executable


def _load_module():
    spec = importlib.util.spec_from_file_location("check_plugin_package", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MODULE = _load_module()

MANIFEST = """name: demo
author: demo-user
display_name: 演示插件
version: 1.0.0
description: 演示插件
repo: https://github.com/demo-user/mohobot-plugin-demo
license: MIT
api_version: 1
"""

MAIN = '''"""演示插件。"""

from __future__ import annotations

from mohobot.api import logger


class Plugin:
    async def on_message(self, bot_id, event, raw):
        return (False, None)

    async def on_msg(self, bot_id, event, raw):
        return None

    async def on_shutdown(self) -> None:
        return None

    def on_config_update(self, config) -> None:
        self.plugin_config = config or {}
'''

SCHEMA = json.dumps(
    {
        "enabled": {"type": "bool", "default": True, "description": "启用"},
        "limit": {"type": "int", "default": 3, "description": "上限"},
    },
    ensure_ascii=False,
)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_package(
    root: Path,
    *,
    manifest: str = MANIFEST,
    main: str = MAIN,
    readme: str | None = "# demo\n",
    license_file: bool = True,
    tests: bool = True,
    schema: str | None = None,
    dir_name: str = "mohobot-plugin-demo",
) -> Path:
    package = root / dir_name
    package.mkdir()
    _write(package / "metadata.yaml", manifest)
    _write(package / "main.py", main)
    if readme is not None:
        _write(package / "README.md", readme)
    if license_file:
        _write(package / "LICENSE", "MIT License\n")
    if tests:
        _write(package / "tests" / "test_demo.py", "def test_ok() -> None:\n    assert True\n")
    if schema is not None:
        _write(package / "_conf_schema.json", schema)
    return package


def _codes(report) -> list[str]:
    return [item.code for item in report.findings]


def _make_zip(source: Path, archive: Path, *, entry_prefix: str) -> Path:
    with zipfile.ZipFile(archive, "w") as zf:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                zf.write(path, f"{entry_prefix}/{path.relative_to(source).as_posix()}")
    return archive


def test_valid_directory_package_passes(tmp_path: Path) -> None:
    package = _make_package(tmp_path, schema=SCHEMA)
    report = MODULE.check_package(package)
    assert report.ok()
    assert report.findings == []
    assert report.manifest is not None and report.manifest.name == "demo"


def test_missing_docs_and_tests_are_warnings_not_errors(tmp_path: Path) -> None:
    package = _make_package(tmp_path, readme=None, license_file=False, tests=False)
    report = MODULE.check_package(package)
    assert report.errors() == []
    codes = _codes(report)
    assert "docs/readme" in codes and "docs/license" in codes and "tests/missing" in codes
    assert report.ok() is True
    assert report.ok(strict=True) is False


def test_invalid_manifest_name_is_error(tmp_path: Path) -> None:
    package = _make_package(tmp_path, manifest=MANIFEST.replace("name: demo", "name: Demo"))
    report = MODULE.check_package(package)
    assert "manifest/invalid" in _codes(report)
    assert report.ok() is False


def test_incompatible_api_version_is_error(tmp_path: Path) -> None:
    package = _make_package(tmp_path, manifest=MANIFEST.replace("api_version: 1", "api_version: 2"))
    report = MODULE.check_package(package)
    assert "manifest/incompatible" in _codes(report)
    assert report.ok() is False


def test_non_async_hook_is_error(tmp_path: Path) -> None:
    main = MAIN.replace("async def on_message", "def on_message")
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert "hooks/not_async" in _codes(report)
    assert report.ok() is False


def test_missing_plugin_class_is_error(tmp_path: Path) -> None:
    package = _make_package(tmp_path, main="VALUE = 1\n")
    report = MODULE.check_package(package)
    assert "hooks/class_missing" in _codes(report)
    assert report.ok() is False


def test_async_config_update_is_error(tmp_path: Path) -> None:
    main = MAIN.replace("def on_config_update", "async def on_config_update")
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert "hooks/config_update_async" in _codes(report)
    assert report.ok() is False


def test_internal_import_is_warning(tmp_path: Path) -> None:
    main = MAIN.replace(
        "from mohobot.api import logger",
        "from mohobot.api import logger\nfrom mohobot.file_store import json_read",
    )
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert report.errors() == []
    assert "imports/internal" in _codes(report)


def test_secret_pattern_is_error(tmp_path: Path) -> None:
    package = _make_package(tmp_path, readme="# demo\n\nAPI_KEY=sk-" + "a" * 30 + "\n")
    report = MODULE.check_package(package)
    assert "secrets/openai_key" in _codes(report)
    assert report.ok() is False


def test_schema_problems_are_warnings(tmp_path: Path) -> None:
    schema = json.dumps(
        {
            "mode": {"type": "unknown", "default": "x"},
            "count": {"type": "int", "default": "3"},
            "nested": {"type": "object"},
        }
    )
    package = _make_package(tmp_path, schema=schema)
    report = MODULE.check_package(package)
    assert report.errors() == []
    codes = _codes(report)
    assert "schema/type" in codes and "schema/default" in codes and "schema/object_items" in codes


def test_directory_name_mismatch_warns(tmp_path: Path) -> None:
    package = _make_package(tmp_path, dir_name="random-dir")
    report = MODULE.check_package(package)
    assert report.errors() == []
    assert "layout/dir_name" in _codes(report)


def test_valid_zip_package_reports_sha256(tmp_path: Path) -> None:
    package = _make_package(tmp_path, schema=SCHEMA)
    archive = _make_zip(package, tmp_path / "demo-1.0.0.zip", entry_prefix="mohobot-plugin-demo")
    report = MODULE.check_package(archive)
    assert report.ok()
    assert len(report.sha256) == 64
    assert report.manifest is not None and report.manifest.name == "demo"


def test_zip_path_traversal_is_error(tmp_path: Path) -> None:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mohobot-plugin-demo/metadata.yaml", MANIFEST)
        zf.writestr("mohobot-plugin-demo/main.py", MAIN)
        zf.writestr("../evil.py", "print('x')\n")
    report = MODULE.check_package(archive)
    assert "archive/invalid" in _codes(report)
    assert report.ok() is False


def test_zip_symlink_is_error(tmp_path: Path) -> None:
    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mohobot-plugin-demo/metadata.yaml", MANIFEST)
        zf.writestr("mohobot-plugin-demo/main.py", MAIN)
        info = zipfile.ZipInfo("mohobot-plugin-demo/link.py")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "target")
    report = MODULE.check_package(archive)
    assert "archive/invalid" in _codes(report)
    assert report.ok() is False


def test_missing_path_is_error(tmp_path: Path) -> None:
    report = MODULE.check_package(tmp_path / "absent")
    assert "path/missing" in _codes(report)


def test_cli_json_and_strict_exit_codes(tmp_path: Path) -> None:
    package = _make_package(tmp_path, readme=None, license_file=False, tests=False)
    json_run = subprocess.run(
        [PYTHON, str(SCRIPT), str(package), "--json"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    assert payload["ok"] is True
    assert payload["counts"]["warn"] >= 3
    assert payload["manifest"]["name"] == "demo"

    strict_run = subprocess.run(
        [PYTHON, str(SCRIPT), str(package), "--strict"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert strict_run.returncode == 1
    assert "未通过" in strict_run.stdout


def test_corrupt_zip_is_reported_instead_of_traceback(tmp_path: Path) -> None:
    archive = tmp_path / "broken.zip"
    archive.write_bytes(b"not a zip file")
    report = MODULE.check_package(archive)
    assert "archive/invalid" in _codes(report)
    assert report.ok() is False
    assert MODULE.report_as_dict(report)["ok"] is False


def test_schema_non_string_type_does_not_crash(tmp_path: Path) -> None:
    package = _make_package(tmp_path, schema=json.dumps({"mode": {"type": ["string"], "default": "x"}}))
    report = MODULE.check_package(package)
    assert "schema/type" in _codes(report)
    assert report.ok() is True


def test_private_key_and_shell_token_are_errors(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    (package / "server.pem").write_text(
        "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----\n", encoding="utf-8"
    )
    (package / "deploy.sh").write_text(
        "export TOKEN=ghp_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6\n", encoding="utf-8"
    )
    report = MODULE.check_package(package)
    codes = _codes(report)
    assert "secrets/private_key" in codes
    assert "secrets/github_token" in codes
    assert report.ok() is False


def test_secret_placeholders_are_warnings(tmp_path: Path) -> None:
    readme = "# demo\n\n设置 API_KEY=sk-" + "x" * 32 + "\n示例 AKIAIOSFODNN7EXAMPLE\n"
    package = _make_package(tmp_path, readme=readme)
    report = MODULE.check_package(package)
    assert report.errors() == []
    codes = _codes(report)
    assert "secrets/openai_key/placeholder" in codes
    assert "secrets/aws_key/placeholder" in codes


def test_directory_over_uncompressed_limit_is_error(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    with (package / "big.bin").open("wb") as handle:
        handle.truncate(101 * 1024 * 1024)
    report = MODULE.check_package(package)
    assert "archive/uncompressed_too_large" in _codes(report)
    assert report.ok() is False


def test_negative_interval_with_tick_is_error(tmp_path: Path) -> None:
    main = MAIN.replace(
        "    async def on_shutdown",
        "    interval_sec = -5\n\n"
        "    async def on_tick(self) -> None:\n"
        "        return None\n\n"
        "    async def on_shutdown",
    )
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert "hooks/interval_invalid" in _codes(report)
    assert report.ok() is False


def test_plugin_class_inside_conditional_block_is_accepted(tmp_path: Path) -> None:
    main = (
        "from __future__ import annotations\n\n"
        "if True:\n"
        "    class Plugin:\n"
        "        async def on_message(self, bot_id, event, raw):\n"
        "            return (False, None)\n"
    )
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert "hooks/class_missing" not in _codes(report)
    assert report.errors() == []


def test_unbound_nested_plugin_class_is_error(tmp_path: Path) -> None:
    main = "def factory():\n    class Plugin:\n        pass\n"
    package = _make_package(tmp_path, main=main)
    assert "hooks/class_missing" in _codes(MODULE.check_package(package))


def test_unreachable_plugin_class_is_error(tmp_path: Path) -> None:
    main = "if False:\n    class Plugin:\n        pass\n"
    package = _make_package(tmp_path, main=main)
    assert "hooks/class_missing" in _codes(MODULE.check_package(package))


def test_inherited_interval_uses_nearest_class_assignment(tmp_path: Path) -> None:
    main = (
        "class Base:\n"
        "    interval_sec = -5\n"
        "    async def on_tick(self):\n"
        "        pass\n\n"
        "class Plugin(Base):\n"
        "    pass\n"
    )
    package = _make_package(tmp_path, main=main)
    assert "hooks/interval_invalid" in _codes(MODULE.check_package(package))
    _write(package / "main.py", main + "    interval_sec = 2\n")
    assert MODULE.check_package(package).ok(strict=True)


def test_oversized_text_is_reported_as_unscanned(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    with (package / "large.py").open("wb") as handle:
        handle.truncate(MODULE.MAX_SCAN_BYTES + 1)
    report = MODULE.check_package(package)
    assert {"secrets/scan_skipped", "code/scan_skipped"} <= set(_codes(report))
    assert not report.ok(strict=True)


def test_base_class_sync_hook_is_error(tmp_path: Path) -> None:
    main = (
        "from __future__ import annotations\n\n"
        "class Base:\n"
        "    def on_message(self, bot_id, event, raw):\n"
        "        return (False, None)\n\n"
        "class Plugin(Base):\n"
        "    pass\n"
    )
    package = _make_package(tmp_path, main=main)
    report = MODULE.check_package(package)
    assert "hooks/not_async" in _codes(report)
    assert report.ok() is False


def test_logo_missing_warns(tmp_path: Path) -> None:
    package = _make_package(tmp_path, manifest=MANIFEST + "logo: logo.png\n")
    report = MODULE.check_package(package)
    assert "manifest/logo_missing" in _codes(report)
    assert report.errors() == []


def test_file_symlink_warns(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    (package / "linked.md").symlink_to(package / "README.md")
    report = MODULE.check_package(package)
    assert "layout/symlink" in _codes(report)


def test_directory_symlink_warns(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    target = tmp_path / "outside"
    target.mkdir()
    (target / "secret.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "linked_dir").symlink_to(target, target_is_directory=True)
    report = MODULE.check_package(package, strict=True)
    assert "layout/symlink" in _codes(report)
    assert report.ok(strict=True) is False


def test_requirements_and_invalid_schema_warn(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    (package / "requirements.txt").write_text("requests\n", encoding="utf-8")
    (package / "_conf_schema.json").write_text("{not json", encoding="utf-8")
    report = MODULE.check_package(package)
    codes = _codes(report)
    assert "deps/requirements" in codes
    assert "schema/invalid_json" in codes
    assert report.errors() == []


def test_repo_naming_mismatch_warns(tmp_path: Path) -> None:
    manifest = MANIFEST.replace(
        "repo: https://github.com/demo-user/mohobot-plugin-demo",
        "repo: https://github.com/demo-user/other-repo",
    )
    package = _make_package(tmp_path, manifest=manifest)
    report = MODULE.check_package(package)
    assert "manifest/repo_naming" in _codes(report)
    assert report.errors() == []


def test_non_zip_file_is_error(tmp_path: Path) -> None:
    path = tmp_path / "plugin.txt"
    path.write_text("x", encoding="utf-8")
    report = MODULE.check_package(path)
    assert "path/type" in _codes(report)


def test_strict_exempts_directory_name_hint(tmp_path: Path) -> None:
    package = _make_package(tmp_path, dir_name="demo-main")
    report = MODULE.check_package(package)
    assert "layout/dir_name" in _codes(report)
    assert report.ok(strict=True) is True


def test_strict_fails_on_missing_readme(tmp_path: Path) -> None:
    package = _make_package(tmp_path, readme=None)
    report = MODULE.check_package(package)
    assert report.ok(strict=True) is False


def test_zip_json_root_is_not_stale_temp_path(tmp_path: Path) -> None:
    package = _make_package(tmp_path)
    archive = _make_zip(package, tmp_path / "demo-1.0.0.zip", entry_prefix="mohobot-plugin-demo")
    report = MODULE.check_package(archive)
    payload = MODULE.report_as_dict(report)
    assert payload["archive"] is True
    assert payload["root"] == ""
    assert len(payload["sha256"]) == 64
