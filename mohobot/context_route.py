"""Shared validation for context route and storage identifiers."""
from __future__ import annotations

import re
from collections.abc import Set
from pathlib import Path

_SAFE_CONTEXT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_CHAT_ID_RE = re.compile(r"[0-9]{1,20}\Z")


def validate_context_id(value: str, label: str) -> str:
    """Validate a bot/session path component used by context storage."""
    if not isinstance(value, str) or not _SAFE_CONTEXT_ID.fullmatch(value):
        raise ValueError(f"{label} 无效")
    return value


def validate_chat_type(chat_type: str) -> str:
    """Validate the only supported context chat-type directories."""
    if chat_type not in ("private", "group"):
        raise ValueError("chat_type 无效")
    return chat_type


def validate_chat_id(chat_id: str) -> str:
    """Validate a OneBot numeric chat ID before deriving a path or lock key."""
    if not isinstance(chat_id, str) or not _CHAT_ID_RE.fullmatch(chat_id):
        raise ValueError("chat_id 无效")
    return chat_id


def validate_session_id(session_id: str) -> str:
    """Validate a private-session identifier used as a filename stem."""
    return validate_context_id(session_id, "session_id")


def validate_context_route(bot_id: str, chat_type: str, chat_id: str) -> None:
    """Validate all context route components before filesystem access."""
    validate_context_id(bot_id, "bot_id")
    validate_chat_type(chat_type)
    validate_chat_id(chat_id)


def iter_context_chats(
    context_root: Path, bot_list: list[str] | None = None,
    *, skip_bots: Set[str] = frozenset(),
) -> list[tuple[str, Path]]:
    """Validate selected context trees and return their chat directories."""
    chats: list[tuple[str, Path]] = []
    if not context_root.exists():
        return chats
    for bot_dir in sorted(context_root.iterdir()):
        if bot_dir.name in skip_bots or not bot_dir.is_dir():
            continue
        if bot_list is not None and bot_dir.name not in bot_list:
            continue
        validate_context_id(bot_dir.name, "bot_id")
        for type_dir in sorted(p for p in bot_dir.iterdir() if p.is_dir()):
            validate_chat_type(type_dir.name)
            for chat_dir in sorted(p for p in type_dir.iterdir() if p.is_dir()):
                validate_chat_id(chat_dir.name)
                chats.append((type_dir.name, chat_dir))
    return chats
