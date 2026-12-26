# LLM 排除群(group_control.llm_excluded_groups)与完全禁用群回归测试。
# 覆盖: 插件策略、排除群 LLM/ping 静默、命令仍可用、完全禁用群全部静默、热更新。

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests._group_control import load_group_control
from mohobot.message_handler import MessageHandler
from mohobot.models.config import GlobalConfig
from mohobot.models.onebot import GroupMessageEvent, Sender


class _FakeCommandInterceptor:
    async def intercept(self, bot_id, event, raw):
        text = "".join(
            seg.get("data", {}).get("text", "")
            for seg in (event.message or [])
            if isinstance(seg, dict) and seg.get("type") == "text"
        ).strip()
        if text == "/插件命令":
            return (True, "插件回复")
        return (False, None)


class _RecordingWS:
    def __init__(self):
        self.sent = []
        self._bot_manager = _FakeBotManager()

    async def send_group_msg(self, bot_id, group_id, message, **kw):
        self.sent.append(("group", group_id, message))

    async def send_private_msg(self, bot_id, user_id, message, **kw):
        self.sent.append(("private", user_id, message))


class _FakeBotManager:
    def note_group_message(self, bot_id, group_id):
        return None

    def get(self, bot_id):
        if bot_id == "bot_001":
            from types import SimpleNamespace
            return SimpleNamespace(qq=1000, bot_id="bot_001")
        return None


class _RecordingLLM:
    def __init__(self):
        self.call_count = 0

    def chat_stream(self, *args, **kwargs):
        self.call_count += 1
        return self._gen()

    async def _gen(self):
        yield ("桩回复", True)


def _group_event(group_id, text, message_id=1, extra_segs=None):
    segs = extra_segs or []
    return GroupMessageEvent(
        time=0, self_id=1000, post_type="message", message_type="group",
        message_id=message_id, user_id=2001, group_id=group_id,
        sender=Sender(user_id=2001, nickname="测试用户"),
        message=segs + [{"type": "text", "data": {"text": text}}],
    )


class _FakeCtxMgr:
    def __init__(self):
        self.appended = []

    async def load_context(self, bot_id, chat_type, chat_id):
        return []

    async def append_context(self, bot_id, chat_type, chat_id, msgs):
        self.appended.append((bot_id, chat_type, chat_id, msgs))


def _handler(plugins, ws, llm, ctx):
    h = MessageHandler.__new__(MessageHandler)
    h._global_config = GlobalConfig()
    h._plugins = plugins
    h._interceptors = [_FakeCommandInterceptor()]
    h._llm = llm
    h._ctx_mgr = ctx
    h._ws = ws
    h._group_recent_count = 0
    h._perception_text = {}
    h._group_recent_msgs = {}
    h._group_mid_window = {}
    h._writer_registry = {}
    h._quote_cache = {}
    h._repeat_state = {}
    h._last_image_time = {}
    h._data_dir = "."
    h._emotion = None
    h._db = None
    h._image_cache = None
    h._command_handler = None
    h._forward_min_len = 600
    h._forward_chunk_chars = 1000
    return h


async def test_excluded_group_silences_llm(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="1127440436")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        ev = _group_event(1127440436, "你好", extra_segs=[{"type": "at", "data": {"qq": "1000"}}])
        await h._handle_message("bot_001", ev, {})
        assert llm.call_count == 0
        assert ctx.appended == []
        assert ws.sent == []
        assert h._group_llm_excluded(1127440436) is True
        assert h._group_llm_excluded("1127440436") is True
        assert h._group_llm_excluded(123) is False
    finally:
        await plugins.shutdown_plugins()


async def test_excluded_group_ping_silent(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="1127440436")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        await h._handle_message("bot_001", _group_event(1127440436, "ping"), {})
        assert ws.sent == []
        assert llm.call_count == 0
    finally:
        await plugins.shutdown_plugins()


async def test_non_excluded_group_uses_llm(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="1127440436")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        calls = []

        async def _stub_stream(bot_id, event, context, raw):
            calls.append((bot_id, event.group_id))
            await h._send_reply(bot_id, event, "桩回复")
            return "桩回复"

        h._stream_llm_reply = _stub_stream
        ev = _group_event(777, "你好", extra_segs=[{"type": "at", "data": {"qq": "1000"}}])
        await h._handle_message("bot_001", ev, {})
        assert len(calls) == 1
        assert len(ctx.appended) == 1
        assert ws.sent
    finally:
        await plugins.shutdown_plugins()


async def test_excluded_group_plugin_command_still_works(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="1127440436")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        ev = _group_event(1127440436, "/插件命令")
        await h._handle_message("bot_001", ev, {})
        assert llm.call_count == 0
        assert ("group", 1127440436, "插件回复") in ws.sent
    finally:
        await plugins.shutdown_plugins()


async def test_disabled_group_silences_everything(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="", disabled="3003")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        ab_calls = []

        class _AB:
            async def command(self, bot_id, event, args):
                ab_calls.append(args)
                return "AB回复"

        h._persona_ab = _AB()
        for text, segs in (
            ("/插件命令", None),
            ("ping", None),
            ("你好", [{"type": "at", "data": {"qq": "1000"}}]),
            ("/ab 测试", None),
            ("随便说点什么", None),
        ):
            ev = _group_event(3003, text, extra_segs=segs)
            await h._handle_message("bot_001", ev, {})
        assert ab_calls == []
        assert ws.sent == []
        assert llm.call_count == 0
        assert ctx.appended == []
        assert h._group_disabled(3003) is True
        assert h._group_disabled("3003") is True
        assert h._group_disabled(3004) is False
    finally:
        await plugins.shutdown_plugins()


async def test_plugin_policy_config_hot_update(tmp_path: Path) -> None:
    plugins = await load_group_control(tmp_path, llm="", disabled="")
    try:
        ctx, llm, ws = _FakeCtxMgr(), _RecordingLLM(), _RecordingWS()
        h = _handler(plugins, ws, llm, ctx)
        calls = []

        async def _stub_stream(bot_id, event, context, raw):
            calls.append((bot_id, event.group_id))
            return "桩回复"

        h._stream_llm_reply = _stub_stream
        ev = _group_event(900, "你好", extra_segs=[{"type": "at", "data": {"qq": "1000"}}])
        await h._handle_message("bot_001", ev, {})
        assert len(calls) == 1

        result = await plugins.commit_plugin_config("group_control", {"llm_excluded_groups": ["900"]})
        assert result is not None and result["application"] == "applied"
        await h._handle_message("bot_001", ev, {})
        assert len(calls) == 1

        result = await plugins.commit_plugin_config("group_control", {
            "llm_excluded_groups": [], "disabled_groups": "900",
        })
        assert result is not None and result["application"] == "applied"
        sent_before = len(ws.sent)
        await h._handle_message("bot_001", ev, {})
        assert len(calls) == 1
        assert len(ws.sent) == sent_before
    finally:
        await plugins.shutdown_plugins()
