from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

PLUGIN_SRC = Path(__file__).resolve().parent.parent / "plugins" / "group_control"


async def load_group_control(
    tmp_path: Path,
    *,
    llm: Any = None,
    disabled: Any = None,
):
    from mohobot.interceptors.plugin_system import PluginSystem

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PLUGIN_SRC, plugins_dir / "group_control")
    system = PluginSystem(plugins_dir=str(plugins_dir), data_dir=str(tmp_path / "data"))
    assert await system.load_plugins() == 1
    patch: dict[str, Any] = {}
    if llm is not None:
        patch["llm_excluded_groups"] = llm
    if disabled is not None:
        patch["disabled_groups"] = disabled
    if patch:
        result = await system.commit_plugin_config("group_control", patch)
        assert result is not None and result["application"] == "applied", result
    return system
