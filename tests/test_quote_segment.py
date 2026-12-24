"""长引文(歌词/台词)分段保护回归测试。

背景: LLM 回复里引用歌词时, 按标点+长度切分会把引号内的一句歌词切碎,
如 "那就唱副歌吧：“乘破冰的船，/ 将涌动的爱收揽…" 应改为引文整体一段。

覆盖:
1. 完整回复: 引文整体成段, 引文前(冒号结尾)与引文后各自成段
2. 流式未闭合: 引文未收到右引号前绝不在引文中间切分
3. 短引语: 引号内长度不足阈值时走普通分段(不触发保护)
4. 引号前无边界: 引文与前面的文字黏在一起成段
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.message_handler import MessageHandler


def _handler(min_len: int = 12, max_len: int = 60) -> MessageHandler:
    h = MessageHandler.__new__(MessageHandler)  # 仅测试切分方法绑定
    h._seg_min_len = min_len
    h._seg_max_len = max_len
    return h


def test_full_reply_quote_isolation():
    h = _handler()
    text = (
        "欸，《越冰船》呀！天依超喜欢这首的。\n"
        "那就唱副歌吧：“乘破冰的船，\n"
        "将涌动的爱收揽，以热泪解封沉眠河水，\n"
        "风暴无法将我阻拦”…好听吗？"
    )
    flushed = h._flush_ready_segments(text)
    segments = flushed["segments"] + ([flushed["rest"]] if flushed["rest"].strip() else [])
    assert "乘破冰的船，\n将涌动的爱收揽" in segments[1] or any(
        "乘破冰的船" in s and "风暴无法将我阻拦" in s for s in segments
    ), segments  # 引文整体在一段内
    assert any("那就唱副歌吧" in s and "乘" not in s for s in segments), segments
    assert any("好听吗" in s for s in segments), segments
    # 引文不得跨段拆开: 不存在一段以 引文开头却无右引号 的段
    for s in segments:
        if s.count("\u201c") > s.count("\u201d"):
            raise AssertionError(f"引文被切断: {s!r}")
    print("[1] 完整回复引文整体成段 OK")


def test_streaming_unclosed_quote_hold():
    h = _handler()
    # 流式中途: 右引号未到 → 引文部分必须留在缓冲, 只允许引号前文字成段
    flushed = h._flush_ready_segments("那就唱副歌吧：“乘破冰的船，\n将涌动的爱收揽，")
    assert flushed["segments"] == ["那就唱副歌吧："], flushed
    assert flushed["rest"].startswith("“乘破冰的船"), flushed
    # 补上右引号与结尾 → 引文整体成段
    flushed2 = h._flush_ready_segments(flushed["rest"] + "风暴无法将我阻拦”…好听吗？")
    assert any(s.startswith("“乘破冰的船") and s.endswith("”") for s in flushed2["segments"]), flushed2
    print("[2] 流式未闭合引文保持完整 OK")


def test_short_quote_not_triggered():
    h = _handler()
    text = '她说“你好呀”然后潇洒地转身就离开了，留下我一个人在原地愣愣地站着不动。'
    flushed = h._flush_ready_segments(text)
    joined = "".join(flushed["segments"]) + flushed["rest"]
    assert joined == text, joined  # 短引语不触发保护, 内容不丢
    print("[3] 短引语走普通分段 OK")


def test_quote_glued_with_prefix():
    h = _handler()
    # 引号前文字无边界 → 与引文黏在一起成段(不在句中硬切)
    text = "我最近一直在单曲循环“乘破冰的船将涌动的爱收揽以热泪解封沉眠河水风暴无法将我阻拦”这首作品"
    flushed = h._flush_ready_segments(text)
    all_text = "".join(flushed["segments"]) + flushed["rest"]
    assert all_text == text, all_text
    # 引文不能与前后文字断开: 引文所在段应包含完整引文
    quote_seg = [s for s in flushed["segments"] if "乘破冰的船" in s]
    assert quote_seg and quote_seg[0].count("\u201c") == quote_seg[0].count("\u201d"), flushed
    print("[4] 引号前无边界黏合 OK")


def _one_shot_segments(h: MessageHandler, text: str) -> list[str]:
    flushed = h._flush_ready_segments(text)
    return flushed["segments"] + ([flushed["rest"]] if flushed["rest"].strip() else [])


def _streamed_segments(h: MessageHandler, text: str, chunk_size: int) -> list[str]:
    """Mirror the streaming caller's incremental flush/final-buffer behavior."""
    emitted: list[str] = []
    buffer = ""
    for start in range(0, len(text), chunk_size):
        buffer += text[start:start + chunk_size]
        flushed = h._flush_ready_segments(buffer)
        emitted.extend(flushed["segments"])
        buffer = flushed["rest"]
    if buffer.strip():
        emitted.append(buffer)
    return emitted


def _non_whitespace(text: str) -> str:
    return "".join(ch for ch in text if not ch.isspace())


def test_long_quote_prefixes_obey_segment_max():
    h = _handler(max_len=60)
    quote = "“" + "引文内容" * 20 + "”"
    cases = [
        "前缀内容，" * 20 + quote + "尾声。",  # boundaries within the max window
        "前缀内容" * 20 + quote + "尾声。",    # no boundary: force-cut prefix only
    ]
    for text in cases:
        parts = _one_shot_segments(h, text)
        joined = "".join(parts)
        assert _non_whitespace(joined) == _non_whitespace(text), (parts, text)
        quote_parts = [part for part in parts if quote in part]
        assert len(quote_parts) == 1 and quote_parts[0].count("“") == quote_parts[0].count("”"), parts
        assert all(len(part) <= h._seg_max_len for part in parts if quote not in part), parts
        quote_prefix = quote_parts[0].split(quote, 1)[0]
        assert len(quote_prefix) <= h._seg_max_len, parts
    print("[5] 长引文前缀在上限内分段且引文完整 OK")


def test_short_body_and_long_quote_prefix_without_boundary():
    h = _handler(max_len=60)
    short_text = "简短正文。"
    assert _one_shot_segments(h, short_text) == [short_text]

    quote = "“" + "完整引文内容" * 3 + "”"
    text = "短前缀" + quote
    parts = _one_shot_segments(h, text)
    assert any(part.startswith("短前缀") and quote in part for part in parts), parts
    assert _non_whitespace("".join(parts)) == _non_whitespace(text), parts
    print("[6] 短正文及短无边界前缀保持原行为 OK")


def test_multiple_blank_lines_do_not_make_segments():
    h = _handler(max_len=60)
    text = "第一段正文足够长。" + "\n" * 8 + "第二段正文足够长。"
    parts = _one_shot_segments(h, text)
    assert parts == ["第一段正文足够长。\n\n", "第二段正文足够长。"], parts
    assert all(part.strip() for part in parts), parts
    assert "\n\n\n" not in "".join(parts), parts  # extra blank lines are normalized
    assert _non_whitespace("".join(parts)) == _non_whitespace(text), parts
    print("[7] 连续四个以上换行不产生空白段且正文完整 OK")


def test_trailing_whitespace_is_not_a_segment():
    h = _handler(max_len=60)
    text = "正文内容。" + "\n" * 6
    flushed = h._flush_ready_segments(text)
    assert all(part.strip() for part in flushed["segments"]), flushed
    assert not flushed["rest"].strip(), flushed
    assert _non_whitespace("".join(flushed["segments"]) + flushed["rest"]) == _non_whitespace(text)
    print("[8] 流末纯空白不形成段 OK")


def test_stream_and_one_shot_non_whitespace_match():
    h = _handler(max_len=60)
    quote = "“" + "长引文，内容" * 8 + "”"
    cases = [
        "前缀无边界" * 12 + quote + "尾声。",
        "前缀内容，" * 18 + quote + "\n\n\n\n短正文。",
        "短正文。",
        "普通正文" * 18 + "\n\n\n\n后续内容。",
    ]
    for text in cases:
        expected = _non_whitespace("".join(_one_shot_segments(h, text)))
        for chunk_size in (1, 7, 19):
            actual = _non_whitespace("".join(_streamed_segments(h, text, chunk_size)))
            assert actual == expected, (text, chunk_size, expected, actual)
    print("[8] 一次性/流式非空白字符序列一致 OK")


async def main() -> None:
    test_full_reply_quote_isolation()
    test_streaming_unclosed_quote_hold()
    test_short_quote_not_triggered()
    test_quote_glued_with_prefix()
    test_long_quote_prefixes_obey_segment_max()
    test_short_body_and_long_quote_prefix_without_boundary()
    test_multiple_blank_lines_do_not_make_segments()
    test_trailing_whitespace_is_not_a_segment()
    test_stream_and_one_shot_non_whitespace_match()
    print("\nALL QUOTE SEGMENT TESTS PASSED")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())