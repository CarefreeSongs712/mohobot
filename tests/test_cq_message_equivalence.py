"""CQ/array routing equivalence, signed quotes and immutable input regression."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.ban.ban_filter import BanInterceptor
from mohobot.bot_manager import BotInstance, BotManager
from mohobot.interceptors.command_handler import CommandHandler
from mohobot.message_handler import MessageHandler
from mohobot.models.config import BotConfig, GlobalConfig, ReplyConfig
from mohobot.models.onebot import GroupMessageEvent, PrivateMessageEvent
from mohobot.utils.cq_code import (
    extract_at_targets, extract_image_urls, extract_plain_text,
)


def _raw(message, *, private=False, group_id=42, mid=100):
    return {
        "time": 1700000000, "self_id": 111, "post_type": "message",
        "message_type": "private" if private else "group", "group_id": group_id,
        "message_id": mid, "user_id": 999,
        "message": message, "sender": {"user_id": 999, "nickname": "用户"},
    }


def _event(message, **kw):
    raw = _raw(message, **kw)
    cls = PrivateMessageEvent if kw.get("private") else GroupMessageEvent
    return cls.from_dict(raw), raw


class _Context:
    def __init__(self):
        self.saved = []

    async def load_context(self, *args):
        return []

    async def append_context(self, *args, **kwargs):
        self.saved.extend(args[3])
        return True


class _LLM:
    def __init__(self):
        self.messages = []

    async def chat_stream(self, **kw):
        self.messages.append(kw["event"].message)
        yield "模型回复", True


class _WS:
    def __init__(self, bm):
        self._bot_manager = bm
        self.sent = []
        self.api = []

    async def send_group_msg(self, bot_id, chat_id, message, **kw):
        self.sent.append((bot_id, chat_id, message))

    send_private_msg = send_group_msg

    async def send_to_bot(self, bot_id, action, params, **kw):
        self.api.append((bot_id, action, params))
        if action == "get_image":
            return {"status": "ok", "data": {"base64": "aW1hZ2U="}}
        if action == "get_msg":
            return {"status": "ok", "data": {
                "sender": {"user_id": 333, "nickname": "引用用户"},
                "message": "引用正文 &amp;#91;CQ:at,qq=111&amp;#93;",
            }}
        return {"status": "ok", "data": {}}

    async def get_nickname(self, *args):
        return "引用用户"


class _PolicyPlugins:
    def __init__(self, llm_excluded=()):
        self._llm_excluded = set(llm_excluded)

    def group_llm_excluded(self, group_id):
        return group_id in self._llm_excluded

    def group_disabled(self, group_id):
        return False

    async def collect_perception(self, bot_id, event, raw):
        return ""

    async def dispatch_observed(self, bot_id, event, raw, *, allow_no_prefix=True):
        return (False, None)

    async def intercept(self, bot_id, event, raw):
        return (False, None)

    async def dispatch_notice(self, bot_id, event, raw):
        return None

    async def dispatch_request(self, bot_id, event, raw):
        return False

    async def dispatch_meta(self, bot_id, event, raw):
        return None


def _handler(tmp_path, **config):
    llm_excluded = config.pop("llm_excluded", ())
    plugins = _PolicyPlugins(llm_excluded) if llm_excluded else None
    bm = BotManager(data_dir=str(tmp_path))
    for bot_id, qq in (("bot_001", 111), ("bot_002", 222)):
        bm._bots[bot_id] = BotInstance(
            bot_id, SimpleNamespace(), BotConfig(bot_id=bot_id, qq=qq),
        )
    ws, ctx, llm = _WS(bm), _Context(), _LLM()
    cfg = GlobalConfig(
        data_dir=str(tmp_path), group_recent_msgs_count=2,
        reply=ReplyConfig(segment_reply=False, reply_quote=False), **config,
    )
    handler = MessageHandler(ws, ctx, llm, plugins, data_dir=str(tmp_path), global_config=cfg,
                             reply_config=cfg.reply)
    return handler, ws, ctx, llm


def test_cq_escaping_and_malformed_arrays_are_safe():
    from mohobot.utils.cq_code import extract_reply_id, message_segments

    text = "&#91;CQ:at,qq=111&#93; &amp;#91;literal&amp;#93;"
    assert extract_at_targets(text) == []
    assert extract_plain_text(text) == "[CQ:at,qq=111] &#91;literal&#93;"
    assert extract_at_targets("[CQ:at,qq=all][CQ:at][CQ:at,qq=]") == []
    array = [None, 4, {}, {"type": "at", "data": []},
             {"type": "text", "data": {"text": None}},
             {"type": "text", "data": {"text": "&amp;#91;"}},
             {"type": "image", "data": "bad"},
             {"type": "custom", "data": {"key": "value"}}]
    original = copy.deepcopy(array)
    assert extract_plain_text(array) == "&amp;#91;"
    assert extract_at_targets(array) == []
    assert extract_image_urls(array) == []
    assert extract_reply_id(array) == ""
    view = message_segments(array)
    assert view[-1] == {"type": "custom", "data": {"key": "value"}}
    view[-1]["data"]["key"] = "changed"
    assert array == original
    for invalid in (None, 13, {"type": "at"}):
        assert message_segments(invalid) == []
        assert extract_plain_text(invalid) == ""


async def test_group_mentions_quotes_and_signed_ids_match(tmp_path):
    h, ws, _, _ = _handler(tmp_path)
    own, other = (ws._bot_manager.get(b) for b in ("bot_001", "bot_002"))
    for mid in ("91", "-92", "123", "0"):
        own.record_sent_message("group", 42, mid)
    other.record_sent_message("group", 42, "93")
    own.record_sent_message("group", 43, "94")
    try:
        for msg in ("[CQ:at,qq=111] 内容", [{"type": "at", "data": {"qq": 111}}]):
            ev, _ = _event(msg)
            assert ev.is_mentioned("111")
            assert await h._should_respond_to_group("bot_001", ev)
            assert h._mentioned_bot_ids(ev) == {"bot_001"}
            assert h._mention_restricts_command("bot_002", ev)
        for rid, expected, normalized in (
            ("91", True, "91"), ("-92", True, "-92"),
            ("00123", True, "123"), ("-0", True, "0"),
            ("93", False, "93"), ("94", False, "94"),
            ("95", False, "95"), ("bad", False, ""),
        ):
            for message in (f"[CQ:reply,id={rid}] 内容", [
                {"type": "reply", "data": {"id": rid}},
                {"type": "text", "data": {"text": "内容"}},
            ]):
                ev, _ = _event(message)
                assert await h._is_reply_to_bot("bot_001", ev) is expected
                assert await h._should_respond_to_group("bot_001", ev) is expected
                assert h._extract_reply_id(ev) == normalized
        for message in ("[CQ:at,qq=all] 内容", "&#91;CQ:at,qq=111&#93; 内容",
                        "[CQ:at,qq=] 内容", "[CQ:reply] 内容"):
            ev, _ = _event(message)
            assert not await h._should_respond_to_group("bot_001", ev)
            assert h._mentioned_bot_ids(ev) == set()
        assert ws.api == [], "群门控不能用 get_msg 推测归属"
    finally:
        await h.close()


async def test_signed_cq_quote_content_is_resolved_once(tmp_path):
    h, ws, _, _ = _handler(tmp_path)
    ev, _ = _event("[CQ:reply,id=-92] 我也赞同")
    try:
        text = await h._resolve_quoted_display("bot_001", ev)
        assert text == "引用用户(333): 引用正文 &#91;CQ:at,qq=111&#93;"
        assert await h._resolve_quoted_display("bot_001", ev) == text
        assert ws.api == [("bot_001", "get_msg", {"message_id": -92})]
        assert await h._build_user_store_content("bot_001", ev, text) == (
            "【引用消息】\n" + text + "\n\n我也赞同")
    finally:
        await h.close()


async def test_cq_commands_ping_and_ban_target_use_plain_view(tmp_path):
    h, ws, ctx, llm = _handler(tmp_path)
    command = CommandHandler(ctx, llm, ws)

    async def probe(bot_id, event, args):
        return "参数:" + ",".join(args)

    command._commands["probe"] = (probe, "probe")
    h.set_interceptors([command])
    try:
        ev, raw = _event("[CQ:at,qq=111] /probe hello")
        await h.handle_event("bot_001", ev, raw)
        assert "参数:hello" in str(ws.sent)
        ev, raw = _event("[CQ:at,qq=111] PiNg", mid=101)
        await h.handle_event("bot_001", ev, raw)
        assert "PONG" in str(ws.sent)
        assert llm.messages == []
        for msg in ("[CQ:at,qq=111] /ban [CQ:at,qq=333] 1d 原因", [
            {"type": "at", "data": {"qq": "111"}},
            {"type": "text", "data": {"text": " /ban "}},
            {"type": "at", "data": {"qq": "333"}},
            {"type": "text", "data": {"text": " 1d 原因"}},
        ]):
            ev, _ = _event(msg)
            assert BanInterceptor._extract_text(ev) == "/ban  1d 原因"
            assert BanInterceptor._extract_at(ev) == "333"
    finally:
        await h.close()


async def test_cq_images_normalize_without_changing_raw_or_input(tmp_path):
    for i, message in enumerate(("[CQ:at,qq=111] 看图[CQ:image,file=pic.jpg]", [
        {"type": "at", "data": {"qq": "111"}},
        {"type": "text", "data": {"text": " 看图"}},
        {"type": "image", "data": {"file": "pic.jpg"}},
    ])):
        root = tmp_path / str(i)
        h, ws, ctx, llm = _handler(root)
        event, raw = _event(message)
        original = copy.deepcopy(raw)
        try:
            await h.handle_event("bot_001", event, raw)
            assert raw == original and event.message == original["message"]
            assert llm.messages and extract_image_urls(llm.messages[0]) == [
                "data:image/jpeg;base64,aW1hZ2U="]
            assert len(ctx.saved) == 2
            assert ctx.saved[0]["content"] == "看图 [图片]"
            assert h._group_recent_msgs["bot_001:42"][0]["image_file"] == "pic.jpg"
            assert ws.api == [("bot_001", "get_image", {"file": "pic.jpg"})] * 2
        finally:
            await h.close()
        lines = (root / "history/group/42.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        archived = json.loads(lines[0])
        assert archived["message"] == original["message"]


async def test_cq_private_image_rate_limit_and_group_guards(tmp_path):
    h, ws, _, llm = _handler(tmp_path, llm_excluded=[42], external_service_groups=[43])
    try:
        for gid in (42, 43):
            ev, raw = _event("[CQ:at,qq=111] ping", group_id=gid, mid=gid)
            await h.handle_event("bot_001", ev, raw)
        assert ws.sent == [] and llm.messages == []
        ban = BanInterceptor(data_dir=str(tmp_path), admins=[999])
        h.set_interceptors([ban])
        ev, raw = _event("[CQ:at,qq=111] /ban [CQ:at,qq=333] 1d reason", mid=102)
        await h.handle_event("bot_001", ev, raw)
        assert (await ban.store.is_banned("group:42", "333"))[0]
        blocked, raw = _event("[CQ:at,qq=111] hello", mid=103)
        blocked.user_id = raw["user_id"] = 333
        sent_before = len(ws.sent)
        await h.handle_event("bot_001", blocked, raw)
        assert len(ws.sent) == sent_before and llm.messages == []
        h.set_interceptors([])
        h._last_image_time["bot_001:999"] = __import__("time").time()
        ev, raw = _event("hello[CQ:image,url=https://example.invalid/image]", private=True)
        original = copy.deepcopy(raw)
        await h.handle_event("bot_001", ev, raw)
        assert len(llm.messages) == 1 and extract_image_urls(llm.messages[0]) == []
        assert raw == original and ev.message == original["message"]
    finally:
        await h.close()


async def test_multi_bot_cq_and_array_mentions_only_run_targeted_chat(tmp_path):
    for index, message in enumerate(("[CQ:at,qq=111] 你好", [
        {"type": "at", "data": {"qq": "111"}},
        {"type": "text", "data": {"text": "你好"}},
    ])):
        h, ws, ctx, llm = _handler(tmp_path / str(index))
        try:
            for mid, (bot_id, qq) in enumerate((("bot_001", 111), ("bot_002", 222)), 100):
                ev, raw = _event(copy.deepcopy(message), mid=mid)
                ev.self_id = raw["self_id"] = qq
                await h.handle_event(bot_id, ev, raw)
            assert len(llm.messages) == 1 and len(ctx.saved) == 2
            assert ws.sent and {bot for bot, _, _ in ws.sent} == {"bot_001"}
        finally:
            await h.close()
