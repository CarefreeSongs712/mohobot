"""事件与 OneBot API 工具 — 适配 mohobot 事件模型。

原插件依赖 AstrBot 的 AstrMessageEvent, 这里改为直接操作 mohobot 的
GroupMessageEvent / PrivateMessageEvent(消息段数组)。
"""

from __future__ import annotations

import unicodedata
from typing import Any

from mohobot.models.onebot import GroupMessageEvent, PrivateMessageEvent
from mohobot.utils.cq_code import extract_plain_text


_MAX_DISPLAY_NAME_LEN = 64
# 双向控制符会改变相邻文字的视觉顺序；移除这些控制符，但保留 ZWJ 等正常
# 格式字符，避免拆坏 emoji 序列。HTML/JS 安全由模板 autoescape/tojson 负责。
_BIDI_CONTROL_CHARS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def _is_regional_indicator(ch: str) -> bool:
    return "\U0001f1e6" <= ch <= "\U0001f1ff"


def _truncate_display_name(text: str) -> str:
    """保留 64 码点硬上限，在常见字素簇的边界截断。

    标准库没有 UAX #29 的完整属性表；这里保守合并 ZWJ 两侧，
    不处理 Hangul Jamo、印度文字连写等其他分簇规则。
    """
    if len(text) <= _MAX_DISPLAY_NAME_LEN:
        return text

    boundary = 0
    regional_run = int(_is_regional_indicator(text[0]))
    # 多看一码点，判断上限处是否仍在同一个簇内。
    for index in range(1, _MAX_DISPLAY_NAME_LEN + 1):
        ch = text[index]
        is_regional = _is_regional_indicator(ch)
        if not (
            ch == "\u200d"
            or text[index - 1] == "\u200d"
            or unicodedata.category(ch).startswith("M")  # 组合附加符、变体选择符
            or "\U0001f3fb" <= ch <= "\U0001f3ff"  # 肤色修饰符
            or "\U000e0020" <= ch <= "\U000e007f"  # emoji 标签
            or (is_regional and regional_run % 2 == 1)  # 连续区域指示符两两配对
        ):
            boundary = index
        regional_run = regional_run + 1 if is_regional else 0
    return text[:boundary]


def sanitize_display_name(value: object, fallback: object = "") -> str:
    """保留正常昵称语义，仅移除控制/方向字符、归一空白并限制长度。"""
    def _clean(raw: object) -> str:
        text = str(raw or "")
        chars = []
        for ch in text:
            category = unicodedata.category(ch)
            if category == "Cc" or ch in _BIDI_CONTROL_CHARS:
                continue
            if category in {"Zl", "Zp", "Zs"}:
                chars.append(" ")
            else:
                chars.append(ch)
        return _truncate_display_name("".join(chars)).strip()

    return _clean(value) or _clean(fallback)


def is_private_chat(event) -> bool:
    return isinstance(event, PrivateMessageEvent)


def get_group_id(event) -> str | None:
    if isinstance(event, GroupMessageEvent):
        return str(event.group_id)
    return None


def get_sender_id(event) -> str:
    return str(event.user_id)


def get_self_id(event) -> str:
    return str(getattr(event, "self_id", 0) or 0)


def get_text(event) -> str:
    return extract_plain_text(event.message) or ""


def extract_at_ids(event) -> list[str]:
    """从消息段中解析 @ 目标 QQ(不含 bot 自身)。"""
    self_id = get_self_id(event)
    result: list[str] = []
    for seg in event.message or []:
        if isinstance(seg, dict) and seg.get("type") == "at":
            qq = str(seg.get("data", {}).get("qq", "") or "")
            if qq and qq != self_id:
                result.append(qq)
    return result


def extract_target_id(event) -> str | None:
    """强娶/求婚目标: @ 优先, 无 @ 返回 None。"""
    ids = extract_at_ids(event)
    if not ids:
        return None
    return ids[0]


def is_allowed_group(group_id: str | None, config: dict) -> bool:
    """群聊白/黑名单判定(配置 whitelist_groups / blacklist_groups)。"""
    if not group_id:
        return False
    blacklist = {str(g) for g in (config.get("blacklist_groups") or [])}
    if group_id in blacklist:
        return False
    whitelist = {str(g) for g in (config.get("whitelist_groups") or [])}
    if whitelist and group_id not in whitelist:
        return False
    return True


async def api_call(ws_server, bot_id: str, action: str, params: dict) -> Any:
    """通用 OneBot API 调用(宽松解析 retcode/status)。

    超时 5s(默认 10s 太长, 串行兜底链会拖慢回复)。
    """
    resp = await ws_server.send_to_bot(bot_id, action, params, wait_response=True, timeout=5.0)
    if not resp:
        return None
    data = resp.get("data")
    return data


async def get_group_member_list(ws_server, bot_id: str, group_id: str) -> list[dict]:
    """获取群成员列表(失败返回空列表)。"""
    data = await api_call(
        ws_server, bot_id, "get_group_member_list", {"group_id": int(group_id)}
    )
    if isinstance(data, list):
        return data
    return []


async def get_group_info(ws_server, bot_id: str, group_id: str) -> dict:
    """获取群信息(失败返回空 dict)。"""
    data = await api_call(
        ws_server, bot_id, "get_group_info", {"group_id": int(group_id)}
    )
    return data if isinstance(data, dict) else {}


def resolve_member_name(members: list[dict], user_id: str, fallback: str) -> str:
    """群成员列表 → 名字(群名片优先, 再昵称; 空白名片视为无)。"""
    safe_fallback = sanitize_display_name(fallback, user_id)
    for m in members:
        if str(m.get("user_id")) == str(user_id):
            card = sanitize_display_name(m.get("card"), "")
            nickname = sanitize_display_name(m.get("nickname"), "")
            return card or nickname or safe_fallback
    return safe_fallback


async def resolve_name(ws_server, bot_id: str, group_id: str, user_id: str, fallback: str) -> str:
    """名字解析: 群名片 → QQ 昵称 → 数字兜底(走框架 get_nickname, 带缓存)。

    群成员列表获取失败时用于兜底, 保证不显示纯数字。
    """
    safe_fallback = sanitize_display_name(fallback, user_id)
    try:
        return sanitize_display_name(
            await ws_server.get_nickname(bot_id, user_id, group_id),
            safe_fallback,
        )
    except Exception:
        return safe_fallback


def build_user_map(members: list[dict]) -> dict[str, str]:
    """群成员列表 → {qq: 名字}(群名片优先, 空白名片回退昵称)。"""
    result: dict[str, str] = {}
    for m in members:
        uid = str(m.get("user_id"))
        card = sanitize_display_name(m.get("card"), "")
        nickname = sanitize_display_name(m.get("nickname"), "")
        result[uid] = card or nickname or sanitize_display_name(uid, "用户")
    return result


def at_segment(qq: str) -> dict:
    return {"type": "at", "data": {"qq": str(qq)}}


def text_segment(text: str) -> dict:
    return {"type": "text", "data": {"text": text}}


def image_url_segment(url: str) -> dict:
    return {"type": "image", "data": {"file": url}}
