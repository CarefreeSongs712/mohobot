"""引用消息内容解析 + 图片消息上下文渲染回归测试。

覆盖:
1. 图片段带 NapCat summary(如 "[动画表情]") → 渲染直接用 summary,
   绝不出现段列表 repr(含 url/file/sub_type)
2. 照片(无 summary): 缓存命中带 "[图片]（概要：…）"; 未命中仅 "[图片]"
   (describe_missing=False 只读缓存, 不现调视觉; True 才下载+识别)
3. 引用(reply)消息解析: get_msg 取内容+发送者+图片概要, 结果带 TTL 缓存
4. 解析失败(查不到/无内容)静默返回 "" 并短缓存, 不重复打接口
5. 引用内容并入该条 user 消息(_build_user_store_content), 供后续轮次追溯
6. 多图概要只附到被描述的首张无 summary 照片, 保持现有文字/表情/引用渲染顺序
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.message_handler import MessageHandler
from mohobot.utils.cq_code import build_cq_code, extract_reply_id, parse_cq_code

# 用户 bug 报告里的真实 NapCat 图片段形状(动画表情, 带 summary)
IMG_STICKER = {
    "type": "image",
    "data": {
        "url": "https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=EhQeyf0-elvu",
        "file": "5DCA4A5F80E5CF9AF9A62031AF47E95A.jpg",
        "sub_type": 1,
        "summary": "[动画表情]",
    },
}

IMG_PHOTO = {
    "type": "image",
    "data": {
        "url": "https://cdn.example.com/photo.jpg",
        "file": "photo.jpg",
    },
}


def _handler(**attrs) -> MessageHandler:
    """按测试惯例用 __new__ 构造, 只绑最小属性集。"""
    h = MessageHandler.__new__(MessageHandler)
    h._ws = None
    h._image_cache = None
    h._llm = None
    h._quote_cache = {}  # 实例级缓存, 避免测试间相互污染
    for k, v in attrs.items():
        setattr(h, k, v)
    return h


class _PeekCache:
    """只实现只读探测(peek)的图片缓存替身。"""

    def __init__(self, desc):
        self._desc = desc

    async def peek_description(self, url):
        return self._desc


class _DescribeCache:
    """带下载+视觉(get_or_describe)的图片缓存替身。"""

    def __init__(self, desc):
        self._desc = desc

    async def get_or_describe(self, url, vision_callback=None):
        return "/tmp/cached.jpg", self._desc

    async def peek_description(self, url):
        return self._desc


async def test_sticker_uses_summary_no_repr():
    h = _handler()
    out = await h._render_message_content("bot_001", [IMG_STICKER])
    assert out == "[动画表情]", out
    # 绝不出现段列表 repr / url / file
    for bad in ("'type'", "'data'", "http", "sub_type", "fileid"):
        assert bad not in out, out


async def test_text_plus_sticker():
    h = _handler()
    msg = [{"type": "text", "data": {"text": "哈哈哈"}}, IMG_STICKER]
    out = await h._render_message_content("bot_001", msg)
    assert out == "哈哈哈 [动画表情]", out


async def test_photo_peek_hit_includes_summary():
    h = _handler(_image_cache=_PeekCache("一只橘猫"))
    out = await h._render_message_content("bot_001", [IMG_PHOTO])
    assert out == "[图片]（概要：一只橘猫）", out


async def test_photo_peek_miss_is_plain_placeholder():
    # describe_missing=False(上下文存储): 缓存未命中不现调视觉, 只留 [图片]
    h = _handler(_image_cache=_PeekCache(None))
    out = await h._render_message_content("bot_001", [IMG_PHOTO])
    assert out == "[图片]", out


async def test_photo_describe_when_missing_for_quote():
    # describe_missing=True(引用消息): 缓存未命中会现调视觉
    h = _handler(_image_cache=_DescribeCache("一只蹲在窗台的猫"))
    out = await h._render_message_content("bot_001", [IMG_PHOTO], describe_missing=True)
    assert out == "[图片]（概要：一只蹲在窗台的猫）", out


async def test_bad_desc_keeps_placeholder():
    h = _handler(_image_cache=_DescribeCache("[图片下载失败]"))
    out = await h._render_message_content("bot_001", [IMG_PHOTO], describe_missing=True)
    assert out == "[图片]", out


async def test_two_photos_summary_matches_described_photo():
    first = {"type": "image", "data": {"file": "photo_A.jpg"}}
    second = {"type": "image", "data": {"file": "photo_B.jpg"}}
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="DESC_OF_photo_A.jpg")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", [first, second], describe_missing=describe_missing,
        )
        assert out == "[图片]（概要：DESC_OF_photo_A.jpg） [图片]", out
        describe.assert_awaited_once_with(
            "bot_001", first, describe_missing=describe_missing,
        )


async def test_three_photos_summary_matches_described_photo():
    photos = [
        {"type": "image", "data": {"file": "photo_A.jpg"}},
        {"type": "image", "data": {"file": "photo_B.jpg"}},
        {"type": "image", "data": {"file": "photo_C.jpg"}},
    ]
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="DESC_OF_photo_A.jpg")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", photos, describe_missing=describe_missing,
        )
        assert out == "[图片]（概要：DESC_OF_photo_A.jpg） [图片] [图片]", out
        describe.assert_awaited_once_with(
            "bot_001", photos[0], describe_missing=describe_missing,
        )


async def test_summary_image_before_photo_keeps_own_marker():
    second = {"type": "image", "data": {"file": "photo_B.jpg"}}
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="DESC_OF_photo_B.jpg")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", [IMG_STICKER, second], describe_missing=describe_missing,
        )
        assert out == "[动画表情] [图片]（概要：DESC_OF_photo_B.jpg）", out
        describe.assert_awaited_once_with(
            "bot_001", second, describe_missing=describe_missing,
        )


async def test_all_images_with_summary_skip_description():
    images = [
        IMG_STICKER,
        {"type": "image", "data": {"file": "photo_B.jpg", "summary": "图片"}},
        {"type": "image", "data": {"file": "photo_C.jpg", "summary": "[风景]"}},
    ]
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="UNUSED_DESCRIPTION")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", images, describe_missing=describe_missing,
        )
        assert out == "[动画表情] [图片] [风景]", out
        describe.assert_not_awaited()


async def test_single_photo_summary_matches_described_photo():
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="DESC_OF_photo.jpg")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", [IMG_PHOTO], describe_missing=describe_missing,
        )
        assert out == "[图片]（概要：DESC_OF_photo.jpg）", out
        describe.assert_awaited_once_with(
            "bot_001", IMG_PHOTO, describe_missing=describe_missing,
        )


async def test_photo_summary_does_not_replace_later_image_summary():
    later = {"type": "image", "data": {"file": "photo_B.jpg", "summary": "图片"}}
    describe = AsyncMock(return_value="DESC_OF_photo.jpg")
    h = _handler(_describe_seg_image=describe)
    out = await h._render_message_content("bot_001", [IMG_PHOTO, later])
    assert out == "[图片]（概要：DESC_OF_photo.jpg） [图片]", out
    describe.assert_awaited_once_with("bot_001", IMG_PHOTO, describe_missing=False)


async def test_mixed_segments_keep_photo_marker_and_rendering_order():
    first = {"type": "image", "data": {"file": "photo_A.jpg"}}
    second = {"type": "image", "data": {"file": "photo_B.jpg"}}
    message = [
        {"type": "reply", "data": {"id": "42"}},
        {"type": "text", "data": {"text": "前文"}},
        {"type": "at", "data": {"qq": "123"}},
        IMG_STICKER,
        {"type": "face", "data": {"id": "1"}},
        first,
        {"type": "text", "data": {"text": "两图之间"}},
        second,
        {"type": "text", "data": {"text": "末尾"}},
    ]
    for describe_missing in (False, True):
        describe = AsyncMock(return_value="DESC_OF_photo_A.jpg")
        h = _handler(_describe_seg_image=describe)
        out = await h._render_message_content(
            "bot_001", message, describe_missing=describe_missing,
        )
        assert out == (
            "前文两图之间末尾 [动画表情] [表情] "
            "[图片]（概要：DESC_OF_photo_A.jpg） [图片]"
        ), out
        describe.assert_awaited_once_with(
            "bot_001", first, describe_missing=describe_missing,
        )


def test_build_cq_code_escapes_plain_text_and_validates_reply_id():
    segments = [
        {"type": "text", "data": {"text": "A&B [CQ:at,qq=1] ]"}},
        {"type": "reply", "data": {"id": "123"}},
        {"type": "text", "data": {"text": "尾巴&[]"}},
    ]
    encoded = build_cq_code(segments)
    assert encoded == (
        "A&amp;B &#91;CQ:at,qq=1&#93; &#93;"
        "[CQ:reply,id=123]尾巴&amp;&#91;&#93;"
    )
    assert parse_cq_code(encoded) == segments

    for invalid_id in (
        True, False, 1.5, {}, [], None, "abc", "  ", "+42",
        1 << 63, -(1 << 63) - 1, "9223372036854775808",
        "-9223372036854775809", "9" * 5000, 10**5000,
    ):
        assert build_cq_code([{"type": "reply", "data": {"id": invalid_id}}]) == ""

    for raw_id, canonical in (
        ("00123", "123"),
        ("-0", "0"),
        ("  -42\n", "-42"),
        ((1 << 63) - 1, "9223372036854775807"),
        (-(1 << 63), "-9223372036854775808"),
    ):
        encoded_reply = build_cq_code([{"type": "reply", "data": {"id": raw_id}}])
        assert encoded_reply == f"[CQ:reply,id={canonical}]"
        assert extract_reply_id(encoded_reply) == canonical

    assert build_cq_code([{
        "type": "reply", "data": {"id": -42, "seq": 7},
    }]) == "[CQ:reply,id=-42,seq=7]"



def test_extract_reply_id():
    h = _handler()
    ev = SimpleNamespace(message=[
        {"type": "reply", "data": {"id": "12345"}},
        {"type": "text", "data": {"text": "hi"}},
    ])
    assert h._extract_reply_id(ev) == "12345"
    assert h._extract_reply_id(SimpleNamespace(message=[])) == ""
    assert h._extract_reply_id(SimpleNamespace(
        message=[{"type": "text", "data": {"text": "x"}}])) == ""
    assert h._extract_reply_id(SimpleNamespace(
        message=[{"type": "reply", "data": {"id": "abc"}}])) == ""  # 非法 id
    assert h._extract_reply_id(SimpleNamespace(
        message=[{"type": "reply", "data": {"id": "00123"}}])) == "123"
    assert h._extract_reply_id(SimpleNamespace(
        message=[{"type": "reply", "data": {"id": "-0"}}])) == "0"
    assert h._extract_reply_id(SimpleNamespace(
        message=[{"type": "reply", "data": {"id": "9223372036854775808"}}])) == ""


class _FakeWS:
    """get_msg / get_nickname 假实现, 记录 get_msg 调用次数。"""

    def __init__(self, payload, nickname="李四"):
        self._payload = payload
        self._nickname = nickname
        self.calls = 0

    async def send_to_bot(self, bot_id, action, params, **kw):
        assert action == "get_msg"
        self.calls += 1
        return self._payload

    async def get_nickname(self, bot_id, uid, group_id=None):
        return self._nickname


def _reply_event(reply_id="42"):
    return SimpleNamespace(
        message=[{"type": "reply", "data": {"id": reply_id}}],
        group_id=888,
    )


def _ok_payload(message, uid=123, nickname="李四"):
    return {
        "status": "ok",
        "retcode": 0,
        "data": {"message": message, "sender": {"user_id": uid, "nickname": nickname}},
    }


async def test_resolve_quoted_text():
    ws = _FakeWS(_ok_payload([{"type": "text", "data": {"text": "大家好呀"}}]))
    h = _handler(_ws=ws)
    ev = _reply_event()
    out = await h._resolve_quoted_display("bot_001", ev)
    assert out == "李四(123): 大家好呀", out
    # TTL 缓存: 同一消息重复引用不重复调 get_msg
    out2 = await h._resolve_quoted_display("bot_001", ev)
    assert out2 == out
    assert ws.calls == 1


async def test_resolve_quoted_image_summary():
    ws = _FakeWS(_ok_payload([IMG_STICKER]))
    h = _handler(_ws=ws)
    out = await h._resolve_quoted_display("bot_001", _reply_event())
    assert out == "李四(123): [动画表情]", out


async def test_resolve_quoted_failure_silent_and_negative_cache():
    ws = _FakeWS({"status": "ok", "retcode": 0, "data": None})
    h = _handler(_ws=ws)
    ev = _reply_event("999")
    out = await h._resolve_quoted_display("bot_001", ev)
    assert out == "", out
    # 负缓存: 不重复打接口
    await h._resolve_quoted_display("bot_001", ev)
    assert ws.calls == 1


async def test_quote_failure_when_no_content():
    ws = _FakeWS(_ok_payload([]))
    h = _handler(_ws=ws)
    out = await h._resolve_quoted_display("bot_001", _reply_event("7"))
    assert out == "", out


async def test_build_user_store_with_quote():
    h = _handler()
    ev = SimpleNamespace(message=[{"type": "text", "data": {"text": "我也这么觉得"}}])
    out = await h._build_user_store_content(
        "bot_001", ev, "李四(123): 大家好呀",
    )
    assert out == "【引用消息】\n李四(123): 大家好呀\n\n我也这么觉得", out


async def test_build_user_store_quote_only_message():
    # 引用但无自己的文字: 引用块 + 空白消息标注(cq_code.empty_message_placeholder)。
    # 3c96056 起，空白/仅@ 不再写空 content，而是写类型标注，避免 LLM 收到空 user 消息。
    h = _handler()
    ev = SimpleNamespace(message=[{"type": "reply", "data": {"id": "42"}}])
    out = await h._build_user_store_content(
        "bot_001", ev, "李四(123): 大家好呀",
    )
    assert out == (
        "【引用消息】\n李四(123): 大家好呀\n\n"
        "（用户发送了一条空白消息，未包含文字或附件）"
    ), out


async def test_build_user_store_image_sticker():
    h = _handler()
    ev = SimpleNamespace(message=[IMG_STICKER])
    out = await h._build_user_store_content("bot_001", ev, "")
    assert out == "[动画表情]", out


async def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        import asyncio
        if asyncio.iscoroutinefunction(t):
            await t()
        else:
            t()
        print(f"PASS {t.__name__}")
    print("\nALL REPLY/QUOTE CONTENT TESTS PASSED")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
