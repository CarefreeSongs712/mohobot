"""Per-bot keyword runtime capability and explicit activation protocol.

No rule cache: the matcher and panel inspect the same published BotConfig.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

from mohobot.models.config import BotConfig
from mohobot.services.keyword_editor import (
    KeywordReplyConflictError,
    KeywordReplyEditorError,
    is_keyword_reply_mapping,
    keyword_reply_baseline,
)

RUNTIME_VERSION = 1
_RUNTIME_BASELINE = re.compile(r"^runtime-v1:[0-9a-f]{64}$")


def validate_active_keyword_replies(keyword_replies: Any) -> None:
    """Active rules cannot contain legacy catch-all/ambiguous entries."""
    if not is_keyword_reply_mapping(keyword_replies):
        raise KeywordReplyEditorError("关键词配置格式异常，不能启用", "keyword_reply_entries")
    seen: set[str] = set()
    for row, keyword in enumerate(keyword_replies, 1):
        if not keyword.strip():
            raise KeywordReplyEditorError("启用前请删除或修改空关键词", "keyword_reply_entries", row)
        if keyword.lower() in seen:
            raise KeywordReplyEditorError("启用前请处理仅大小写不同的关键词", "keyword_reply_entries", row)
        seen.add(keyword.lower())


def keyword_runtime_baseline(bot_id: str, keyword_replies: Any, enabled: Any = False) -> str:
    """Bind activation to ordered rules, bot identity and strict stored state."""
    state = enabled if type(enabled) is bool else {"malformed": enabled}
    payload = json.dumps(
        {"version": RUNTIME_VERSION, "bot_id": bot_id,
         "rules": keyword_reply_baseline(bot_id, keyword_replies), "enabled": state},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return "runtime-v1:" + hashlib.sha256(payload).hexdigest()


def validate_keyword_reply_activation(activation: Any) -> bool:
    field = "keyword_reply_activation"
    if not isinstance(activation, dict) or set(activation) != {"version", "enabled", "baseline"}:
        raise KeywordReplyEditorError("启用请求必须包含 version、enabled 和 baseline", field)
    if type(activation["version"]) is not int or activation["version"] != RUNTIME_VERSION:
        raise KeywordReplyEditorError("关键词运行时协议版本不支持", field)
    if type(activation["enabled"]) is not bool:
        raise KeywordReplyEditorError("关键词启用状态必须是布尔值", field)
    baseline = activation["baseline"]
    if not isinstance(baseline, str) or not _RUNTIME_BASELINE.fullmatch(baseline):
        raise KeywordReplyEditorError("关键词运行时基线格式非法", field)
    return activation["enabled"]


def validate_keyword_runtime_baseline(
    bot_id: str, keyword_replies: Any, enabled: Any, activation: Any,
) -> bool:
    requested = validate_keyword_reply_activation(activation)
    expected = keyword_runtime_baseline(bot_id, keyword_replies, enabled)
    if not hmac.compare_digest(expected, activation["baseline"]):
        raise KeywordReplyConflictError(
            "关键词规则或启用状态已变化，请读取最新配置后再保存", "keyword_reply_activation",
        )
    return requested


def build_keyword_reply_runtime(
    bot_id: str, config: BotConfig, stored_enabled: Any = False, *,
    supported: bool = False, current_config: BotConfig | None = None,
) -> dict[str, Any]:
    enabled = stored_enabled is True
    view: dict[str, Any] = {
        "version": RUNTIME_VERSION, "supported": supported, "enabled": enabled,
        "baseline": keyword_runtime_baseline(bot_id, config.keyword_replies, stored_enabled),
        "applied": False,
    }
    if not supported:
        status, message = "unavailable", "当前服务未接入关键词运行时，仍可编辑保存规则"
    elif current_config is not None and (
        current_config.enabled != config.enabled
        or keyword_runtime_baseline(bot_id, current_config.keyword_replies,
                                    current_config.keyword_replies_enabled) != keyword_runtime_baseline(
                                        bot_id, config.keyword_replies, config.keyword_replies_enabled)
    ):
        status, message = "pending_reload", "磁盘配置与在线实例尚未同步，请重新保存或重新连接"
    elif type(stored_enabled) is not bool:
        status, message = "invalid", "关键词启用字段格式异常，运行时按关闭处理"
    elif not enabled:
        status, message = "disabled", "关键词自动回复已关闭，规则仍保留"
    else:
        try:
            validate_active_keyword_replies(config.keyword_replies)
        except KeywordReplyEditorError:
            status, message = "invalid", "关键词规则存在异常，运行时跳过整套规则；请修复或关闭"
        else:
            if config.enabled is not True:
                status, message = "bot_disabled", "Bot 已停用，关键词配置保留"
            elif current_config is None:
                status, message = "offline", "已保存启用配置，Bot 连接后生效"
            elif not config.keyword_replies:
                status, message = "empty", "已启用，暂无规则"
                view["applied"] = True
            else:
                status, message = "active", "关键词自动回复已启用且在线，仍受原群聊触发条件约束"
                view["applied"] = True
    view.update(status=status, message=message)
    return view


class KeywordReplyRuntime:
    """One injected capability shared by the matcher and administration API."""

    def __init__(self, bot_manager):
        self._bot_manager = bot_manager

    def current_config(self, bot_id: str) -> BotConfig | None:
        instance = self._bot_manager.get(bot_id)
        if instance is None or not instance.bound or instance.stale:
            return None
        config = instance.config
        return config if config.bot_id == bot_id else None

    def view(self, bot_id: str, config: BotConfig, stored_enabled: Any = False) -> dict[str, Any]:
        return build_keyword_reply_runtime(
            bot_id, config, stored_enabled, supported=True,
            current_config=self.current_config(bot_id),
        )
