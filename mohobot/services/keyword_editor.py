"""Safe, ordered editor protocol for per-bot keyword replies."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

EDITOR_VERSION = 1
_BASELINE_PATTERN = re.compile(r"^v1:[0-9a-f]{64}$")


class KeywordReplyEditorError(ValueError):
    """A safe-to-return keyword editor validation error."""

    def __init__(self, message: str, field: str, row: int | None = None):
        super().__init__(message)
        self.field = field
        self.row = row

    @property
    def detail(self) -> dict[str, Any]:
        result = {"message": str(self), "field": self.field}
        if self.row is not None:
            result["row"] = self.row
        return result


class KeywordReplyConflictError(KeywordReplyEditorError):
    """The saved keyword content no longer matches the editor baseline."""


def is_keyword_reply_mapping(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(keyword, str) and isinstance(reply, str)
        for keyword, reply in value.items()
    )


def keyword_reply_baseline(bot_id: str, keyword_replies: Any) -> str:
    """Return a non-secret token bound to bot identity and ordered content."""
    if is_keyword_reply_mapping(keyword_replies):
        content: Any = [[keyword, reply] for keyword, reply in keyword_replies.items()]
    else:
        # Read-only malformed legacy values still get an opaque display token.
        content = {"malformed": keyword_replies}
    payload = json.dumps(
        {"version": EDITOR_VERSION, "bot_id": bot_id, "keyword_replies": content},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "v1:" + hashlib.sha256(payload).hexdigest()


def build_keyword_reply_editor(
    bot_id: str,
    keyword_replies: Any,
    *,
    supported: bool = True,
) -> dict[str, Any]:
    valid_mapping = is_keyword_reply_mapping(keyword_replies)
    entries = (
        [{"keyword": keyword, "reply": reply} for keyword, reply in keyword_replies.items()]
        if valid_mapping
        else []
    )
    editable = bool(supported and valid_mapping)
    result: dict[str, Any] = {
        "version": EDITOR_VERSION,
        "entries": entries,
        "baseline": keyword_reply_baseline(bot_id, keyword_replies),
        "editable": editable,
    }
    if not supported:
        result["message"] = "共享 Bot 配置服务不可用，无法安全保存关键词"
    elif not valid_mapping:
        result["message"] = "关键词配置格式异常，当前仅支持只读查看"
    return result


def _keyword_reply_entries_mapping(entries: Any) -> dict[str, str]:
    if not isinstance(entries, list):
        raise KeywordReplyEditorError("关键词列表格式非法", "keyword_reply_entries")
    result: dict[str, str] = {}
    for row, item in enumerate(entries, start=1):
        if not isinstance(item, dict) or set(item) != {"keyword", "reply"}:
            raise KeywordReplyEditorError("每行必须只包含 keyword 和 reply", "keyword_reply_entries", row)
        keyword, reply = item["keyword"], item["reply"]
        if not isinstance(keyword, str):
            raise KeywordReplyEditorError("关键词必须是字符串", "keyword_reply_entries", row)
        if not isinstance(reply, str):
            raise KeywordReplyEditorError("回复必须是字符串", "keyword_reply_entries", row)
        if keyword in result:
            raise KeywordReplyEditorError("关键词不能重复", "keyword_reply_entries", row)
        result[keyword] = reply
    return result


def validate_keyword_reply_request(entries: Any, baseline: Any) -> None:
    """Reject null, coerced types and invalid rows before service delegation."""
    _keyword_reply_entries_mapping(entries)
    if not isinstance(baseline, str) or not _BASELINE_PATTERN.fullmatch(baseline):
        raise KeywordReplyEditorError("关键词基线格式非法", "keyword_reply_baseline")


def validate_keyword_reply_entries(
    entries: Any,
    current_keyword_replies: dict[str, str],
) -> dict[str, str]:
    """Validate an ordered entry array and return its insertion-ordered mapping."""
    result = _keyword_reply_entries_mapping(entries)
    if not is_keyword_reply_mapping(current_keyword_replies):
        raise KeywordReplyEditorError("现有关键词配置格式异常，不能安全编辑", "keyword_reply_entries")

    rows_by_lower: dict[str, list[tuple[str, int]]] = {}
    for row, keyword in enumerate(result, start=1):
        if keyword not in current_keyword_replies and not keyword.strip():
            raise KeywordReplyEditorError("新关键词不能为空", "keyword_reply_entries", row)
        rows_by_lower.setdefault(keyword.lower(), []).append((keyword, row))

    for equivalent_rows in rows_by_lower.values():
        if len(equivalent_rows) > 1 and any(
            keyword not in current_keyword_replies for keyword, _row in equivalent_rows
        ):
            new_row = next(
                row for keyword, row in equivalent_rows
                if keyword not in current_keyword_replies
            )
            raise KeywordReplyEditorError(
                "新关键词不能与其他关键词仅大小写不同",
                "keyword_reply_entries",
                new_row,
            )
    return result


def validate_keyword_reply_baseline(
    bot_id: str,
    current_keyword_replies: Any,
    baseline: Any,
) -> None:
    if not isinstance(baseline, str) or not _BASELINE_PATTERN.fullmatch(baseline):
        raise KeywordReplyEditorError("关键词基线格式非法", "keyword_reply_baseline")
    if not is_keyword_reply_mapping(current_keyword_replies):
        raise KeywordReplyEditorError("现有关键词配置格式异常，不能安全编辑", "keyword_reply_entries")
    expected = keyword_reply_baseline(bot_id, current_keyword_replies)
    if not hmac.compare_digest(expected, baseline):
        raise KeywordReplyConflictError(
            "关键词内容已变化，请重新加载后再保存",
            "keyword_reply_baseline",
        )
