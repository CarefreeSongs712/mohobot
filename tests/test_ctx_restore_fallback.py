"""ctx_restore 单条引用回退（PR #110）和带符号引用恢复（issue #226）回归。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from mohobot.models.onebot import PrivateMessageEvent  # noqa: E402

_PLUGIN_PATH = _ROOT / "plugins" / "ctx_restore" / "main.py"


def _load_plugin_class():
    spec = importlib.util.spec_from_file_location("ctx_restore_plugin_test", _PLUGIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin


class _FakeWS:
    def __init__(self, **responses):
        self._responses = responses
        self.calls = []

    async def send_to_bot(self, bot_id, action, params, wait_response=False, timeout=None):
        self.calls.append((bot_id, action, params))
        return {"status": "ok", "retcode": 0, "data": self._responses[action]}


class _FakeContext:
    def __init__(self):
        self.saved = []

    async def append_context(self, bot_id, chat_type, peer, entries):
        self.saved.append((bot_id, chat_type, peer, entries))
        return True


def _private_event(message):
    raw = {
        "message_type": "private", "user_id": 42,
        "sender": {"user_id": 42}, "message": message,
    }
    return PrivateMessageEvent.from_dict(raw), raw


def _restore_message(reply_id):
    return [
        {"type": "reply", "data": {"id": reply_id}},
        {"type": "text", "data": {"text": " /恢复"}},
    ]


async def _fetch(data):
    Plugin = _load_plugin_class()
    Plugin.inject_ws_server(_FakeWS(get_msg=data))
    p = Plugin()
    return await p._fetch_forward("bot_001", "123")


async def test_plain_quote_falls_back_to_single_node() -> None:
    data = {
        "message": [{"type": "text", "data": {"text": "被引用的普通消息"}}],
        "sender": {"user_id": 42, "nickname": "甲", "card": "甲卡"},
    }
    nodes = await _fetch(data)
    assert isinstance(nodes, list) and len(nodes) == 1, nodes
    node = nodes[0]
    assert node["sender"]["user_id"] == 42
    assert node["sender"]["nickname"] == "甲卡"
    assert node["message"] == data["message"]


async def test_malformed_sender_does_not_raise() -> None:
    data = {
        "message": [{"type": "text", "data": {"text": "被引用"}}],
        "sender": "bad",  # 非 dict，协议异常/测试替身
    }
    nodes = await _fetch(data)
    assert isinstance(nodes, list) and len(nodes) == 1, nodes
    assert nodes[0]["sender"]["user_id"] is None, nodes[0]
    assert nodes[0]["sender"]["nickname"] is None, nodes[0]
    assert nodes[0]["message"] == data["message"]


def test_reply_id_accepts_positive_and_negative_integers() -> None:
    plugin = _load_plugin_class()()
    for reply_id in (123, "123", -123, "-123"):
        event, _ = _private_event(_restore_message(reply_id))
        assert plugin._reply_id(event) == str(reply_id)
    for reply_id in ("123", "-123"):
        event, _ = _private_event(f"[CQ:reply,id={reply_id}] /恢复")
        assert plugin._reply_id(event) == reply_id


async def test_signed_reply_restores_forward_after_confirmation() -> None:
    for reply_id in (123, -123):
        for message in (_restore_message(reply_id), f"[CQ:reply,id={reply_id}] /恢复"):
            plugin_class = _load_plugin_class()
            ws = _FakeWS(
                get_msg={"message": [{"type": "forward", "data": {"id": "forward-1"}}]},
                get_forward_msg={"messages": [{
                    "sender": {"user_id": 42, "nickname": "甲"},
                    "content": [{"type": "text", "data": {"text": "历史消息"}}],
                    "time": 1700000000,
                }]},
            )
            ctx = _FakeContext()
            plugin_class.inject_ws_server(ws)
            plugin_class.inject_context_manager(ctx)
            plugin = plugin_class()
            event, raw = _private_event(message)

            handled, preview = await plugin.on_message("bot_001", event, raw)
            assert handled and "共解析到 1 条消息" in preview, (message, preview)
            assert "回复「确认」写入" in preview
            assert ws.calls == [
                ("bot_001", "get_msg", {"message_id": reply_id}),
                ("bot_001", "get_forward_msg", {"message_id": reply_id}),
            ]
            assert ctx.saved == []

            event, raw = _private_event("确认")
            assert await plugin.on_message("bot_001", event, raw) == (
                True, "已恢复 1 条消息到当前会话上下文。",
            )
            assert ctx.saved == [("bot_001", "private", "42", [
                {"role": "42-甲", "content": "历史消息", "timestamp": 1700000000},
            ])]


async def test_invalid_reply_ids_do_not_call_onebot() -> None:
    plugin_class = _load_plugin_class()
    ws = _FakeWS()
    ctx = _FakeContext()
    plugin_class.inject_ws_server(ws)
    plugin_class.inject_context_manager(ctx)
    plugin = plugin_class()
    messages = [_restore_message(rid) for rid in ("bad", "", None, True, False, 1.5, "²")]
    messages += ["[CQ:reply,id=bad] /恢复", "[CQ:reply,id=] /恢复", "[CQ:reply] /恢复"]
    for message in messages:
        event, raw = _private_event(message)
        assert plugin._reply_id(event) == "", message
        handled, reply = await plugin.on_message("bot_001", event, raw)
        assert handled and "请先引用" in reply, (message, reply)
        assert ws.calls == [], message
    assert ctx.saved == []


if __name__ == "__main__":
    import asyncio

    asyncio.run(test_plain_quote_falls_back_to_single_node())
    asyncio.run(test_malformed_sender_does_not_raise())
    test_reply_id_accepts_positive_and_negative_integers()
    asyncio.run(test_signed_reply_restores_forward_after_confirmation())
    asyncio.run(test_invalid_reply_ids_do_not_call_onebot())
    print("ALL CTX_RESTORE TESTS PASSED")
