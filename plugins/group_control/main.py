from __future__ import annotations

from typing import Any


def _coerce_group_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        group_id = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            group_id = int(text)
        except ValueError:
            return None
    else:
        return None
    return group_id if group_id > 0 else None


def _parse_group_ids(value: Any) -> set[int]:
    if isinstance(value, str):
        items: Any = value.split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = value
    else:
        return set()
    result: set[int] = set()
    for item in items:
        group_id = _coerce_group_id(item.strip() if isinstance(item, str) else item)
        if group_id is not None:
            result.add(group_id)
    return result


class Plugin:
    """群组控管：按群号排除 LLM 聊天回复，或完全禁用 Bot。"""

    info = {"commands": []}

    def __init__(self) -> None:
        self.plugin_config: dict[str, Any] = {
            "llm_excluded_groups": [],
            "disabled_groups": [],
        }

    def _group_ids(self, key: str) -> set[int]:
        config = getattr(self, "plugin_config", None)
        if not isinstance(config, dict):
            return set()
        return _parse_group_ids(config.get(key))

    def group_llm_excluded(self, group_id: Any) -> bool:
        """该群是否跳过 LLM 聊天链(命令与插件仍可用)。"""
        gid = _coerce_group_id(group_id)
        return gid is not None and gid in self._group_ids("llm_excluded_groups")

    def group_disabled(self, group_id: Any) -> bool:
        """该群是否完全禁用 Bot(入站群事件与出站群消息都被拦截)。"""
        gid = _coerce_group_id(group_id)
        return gid is not None and gid in self._group_ids("disabled_groups")
