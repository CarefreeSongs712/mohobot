"""CQ code parser — converts between CQ string format and message segment arrays.

Supports both directions:
  - CQ string → list[dict]  (parse_cq_code)
  - list[dict] → CQ string  (build_cq_code)
"""

import re
from typing import Any

# Regex for CQ code: [CQ:type,key1=val1,key2=val2]
# Handles escaped characters: &#44; (,) &#91; ([) &#93; (]) &amp; (&)
_CQ_CODE_RE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\[\]]*)?)\]")

# Escape mapping for CQ code values
_CQ_ESCAPE_TO_CHAR = {
    "&amp;": "&",
    "&#44;": ",",
    "&#91;": "[",
    "&#93;": "]",
}

_CQ_CHAR_TO_ESCAPE = {v: k for k, v in _CQ_ESCAPE_TO_CHAR.items()}

# 单层解码: 一次扫描完成所有实体替换。分步 str.replace 会二次解码
# (先把 &amp; 还原成 &, 再让 & 参与 &#91; 的匹配), 把用户原文 "&#91;CQ:..."
# 误解成控制段。CQ 规范只要求解码一层。
_CQ_ENTITY_RE = re.compile(r"&(amp|#44|#91|#93);")
_CQ_ENTITY_CHAR = {"amp": "&", "#44": ",", "#91": "[", "#93": "]"}


def _unescape(text: str) -> str:
    """Unescape CQ-encoded text exactly one level."""

    def _replace(match: re.Match[str]) -> str:
        return _CQ_ENTITY_CHAR[match.group(1)]

    return _CQ_ENTITY_RE.sub(_replace, text)


def _escape(text: str) -> str:
    """Escape text for CQ code values."""
    for char, escaped in _CQ_CHAR_TO_ESCAPE.items():
        text = text.replace(char, escaped)
    return text


def _escape_text(text: str) -> str:
    """Escape only the characters reserved in CQ plain-text segments."""
    return text.replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")


def parse_cq_code(message_str: str) -> list[dict[str, Any]]:
    """Parse a CQ-code string into a list of message segment dicts.

    Pure text (not inside [CQ:...]) becomes a 'text' segment.
    """
    segments: list[dict[str, Any]] = []
    last_end = 0

    for match in _CQ_CODE_RE.finditer(message_str):
        start = match.start()

        # Text before this CQ code
        if start > last_end:
            text = _unescape(message_str[last_end:start])
            if text:
                segments.append({"type": "text", "data": {"text": text}})

        cq_type = match.group(1)
        params_str = match.group(2)

        data: dict[str, str] = {}
        if params_str:
            # Split params by comma, respecting that values may contain commas
            # Each param is key=value
            for param in params_str.lstrip(",").split(","):
                if "=" in param:
                    key, _, value = param.partition("=")
                    data[key.strip()] = _unescape(value.strip())

        segments.append({"type": cq_type, "data": data})
        last_end = match.end()

    # Remaining text
    if last_end < len(message_str):
        text = _unescape(message_str[last_end:])
        if text:
            segments.append({"type": "text", "data": {"text": text}})

    return segments


def _normalize_reply_id(value: Any) -> str:
    """Return the canonical int64 decimal reply id, or an empty string."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        if not -(1 << 63) <= value < (1 << 63):
            return ""
        return str(value)
    if not isinstance(value, str):
        return ""

    reply_id = value.strip()
    if not re.fullmatch(r"-?[0-9]+", reply_id):
        return ""
    try:
        number = int(reply_id)
    except ValueError:
        return ""
    if not -(1 << 63) <= number < (1 << 63):
        return ""
    return str(number)


def build_cq_code(segments: list[dict[str, Any]]) -> str:
    """Build a CQ-code string from a list of message segment dicts.

    Each segment is in OneBot array format: {"type": "...", "data": {...}}.
    """
    parts: list[str] = []

    for seg in segments:
        seg_type = seg.get("type", "text")
        data = seg.get("data", {})

        if seg_type == "text":
            parts.append(_escape_text(str(data.get("text", ""))))
        elif seg_type == "reply":
            # Keep builder and extractor on the same signed-integer reply-id contract.
            reply_id = _normalize_reply_id(data.get("id"))
            if not reply_id:
                continue
            params = []
            for key, value in data.items():
                if value is None:
                    continue
                if key == "id":
                    value = reply_id
                params.append(f"{key}={_escape(str(value))}")
            parts.append(f"[CQ:reply,{','.join(params)}]")
        else:
            params = ",".join(f"{k}={_escape(str(v))}" for k, v in data.items() if v is not None)
            if params:
                parts.append(f"[CQ:{seg_type},{params}]")
            else:
                parts.append(f"[CQ:{seg_type}]")

    return "".join(parts)


def message_segments(message: Any) -> list[dict[str, Any]]:
    """Return a detached segment view without decoding array values again.

    Parse control codes before unescaping text, so escaped CQ-looking text never
    becomes a control segment. Skip malformed array entries; preserve unknown
    valid segment types and extension fields. Copy data before callers normalize
    images so the received event and its raw archive keep their original values.
    """
    if isinstance(message, str):
        return parse_cq_code(message)
    if not isinstance(message, list):
        return []
    segments = []
    for seg in message:
        if not isinstance(seg, dict) or not isinstance(seg.get("type"), str) or not seg["type"]:
            continue
        data = seg.get("data", {})
        if data is None:
            data = {}
        if not isinstance(data, dict):
            continue
        segments.append({**seg, "data": dict(data)})
    return segments


def extract_reply_id(message: Any) -> str:
    """Return the first valid signed integer reply id, or an empty string."""
    for seg in message_segments(message):
        if seg["type"] == "reply":
            rid = _normalize_reply_id(seg["data"].get("id"))
            if rid:
                return rid
    return ""


def extract_plain_text(message: str | list[dict[str, Any]]) -> str:
    """Extract plain text from either representation, ignoring malformed data."""
    return "".join(
        text for seg in message_segments(message)
        if seg["type"] == "text" and isinstance(text := seg["data"].get("text"), str)
    ).strip()


def has_meaningful_text(text: str) -> bool:
    """文本是否含可被模型理解的内容(字母/数字/汉字等), 而非纯空白/标点/表情。

    上游网关会以 400 拒绝"内容为空或只有空白/标点"的请求, 因此发请求前
    必须区分"有实质内容"与"只有符号"。Unicode 类别 L(字母)、N(数字)、
    S(符号中的 emoji/货币等)中, 只有 L/N 视为有实质语义; 纯 emoji 串
    (如 👍👀)属于 So, 对文本模型同样没有可回应内容, 归为无实质内容。

    入参不保证是 str: 历史 context 来自磁盘 JSON, 旧版本/插件可能写入 None、
    数字或 OpenAI 多模态的 list[dict]。非字符串按其文本内容判断, 绝不抛异常 ——
    这个函数在每次 LLM 请求构建的热路径上, 一个 TypeError 就会让整轮回复失败。
    """
    import unicodedata

    if text is None:
        return False
    if isinstance(text, list):
        # 多模态: 任一文本段有实质内容即可
        return any(
            has_meaningful_text(part.get("text") if isinstance(part, dict) else part)
            for part in text
        )
    if not isinstance(text, str):
        text = str(text)
    for ch in text:
        if unicodedata.category(ch)[0] in ("L", "N"):
            return True
    return False


def extract_at_targets(message: str | list[dict[str, Any]]) -> list[str]:
    """返回消息里被 @ 的 QQ 号列表(按出现顺序, 去重)。

    纯字符串消息会先按 CQ 码解析; `at` 段的 ``data.qq`` 为 "all" 时跳过
    (@全体不是对某个 bot 的点名)。无法解析的段忽略, 不抛异常。
    """
    targets: list[str] = []
    for seg in message_segments(message):
        if seg["type"] != "at":
            continue
        qq = str(seg["data"].get("qq") or "").strip()
        if not re.fullmatch(r"[0-9]+", qq) or qq in targets:
            continue
        targets.append(qq)
    return targets


def extract_image_urls(message: str | list[dict[str, Any]]) -> list[str]:
    """Extract usable image references from a message.

    Supports:
      - data["url"] (OneBot 标准字段, NapCat 等通常有值)
      - data["file"] 以 "base64://" 开头 (部分实现不发 url,只给 base64)
    返回可直接传给视觉模型的内容引用 (http url 或 data URI)。
    """
    import base64 as _base64

    segments = message_segments(message)

    urls: list[str] = []
    for seg in segments:
        if seg.get("type") != "image":
            continue
        data = seg.get("data", {}) or {}
        url = str(data.get("url", "") or "").strip()
        if url:
            urls.append(url)
            continue
        file_ref = str(data.get("file", "") or "")
        if file_ref.startswith("base64://"):
            b64 = file_ref[len("base64://"):]
            mime = "image/jpeg"
            try:
                head = _base64.b64decode(b64[:64])
                if head[:4] == b"\x89PNG":
                    mime = "image/png"
                elif head[:3] == b"GIF":
                    mime = "image/gif"
                elif head[:2] == b"BM":
                    mime = "image/bmp"
                elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                    mime = "image/webp"
            except Exception:
                pass
            urls.append(f"data:{mime};base64,{b64}")
    return urls


def empty_message_placeholder(chat_type: str, message: str | list[dict[str, Any]]) -> str:
    """空白/仅@消息的提示性标注(替代空 content, 避免 LLM 收到空 user 消息)。

    chat_type: "group" / "private"。message 为原始消息段(或字符串)。
    有非文本段时(表情/语音/视频等)按类型说明, 否则视为纯 @ 或真空消息。
    """
    segments = message_segments(message)
    non_text = [
        seg.get("type") for seg in segments
        if isinstance(seg, dict)
        and seg.get("type") not in ("text", "reply", "at")
    ]
    if "face" in non_text:
        return "（用户只发送了表情，没有附加文字）"
    if "record" in non_text:
        return "（用户只发送了语音，没有附加文字）"
    if "video" in non_text:
        return "（用户只发送了视频，没有附加文字）"
    if "json" in non_text:
        return "（用户只发送了卡片/结构化消息，没有文字）"
    if "forward" in non_text:
        return "（用户转发了合并转发消息，没有附加文字）"
    if "file" in non_text:
        return "（用户只发送了一个文件，没有附加文字）"
    if non_text:
        return f"（用户只发送了非文本内容（{'/'.join(non_text)}），没有附带文字）"
    if chat_type == "group":
        return "（该用户在群里 @ 了机器人，但未附带任何文字内容）"
    return "（用户发送了一条空白消息，未包含文字或附件）"


def symbol_only_placeholder(chat_type: str, text: str) -> str:
    """纯符号消息(标点/emoji, 无字母数字)的标注文本。

    上游网关会拒绝"只有空白/标点"的请求; 这类消息本身也没有可回应的语义,
    用一条说明替代原文, 既让请求合法, 也让模型知道用户只发了符号/表情。
    """
    stripped = (text or "").strip()
    if not stripped:
        return empty_message_placeholder(chat_type, "")
    return f"（用户只发送了表情/符号，没有文字内容：{stripped}）"
