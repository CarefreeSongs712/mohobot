"""群聊 @ 定向指令测试:

规则: 群消息开头 @ 了具体 QQ(包括其他框架的 bot 或普通成员)时, 指令只由被 @ 的 bot 执行。
- @ 一只: 只有它执行, 其余静默(不抽签、插件观察钩子保留副作用但不消费、不进 LLM)
- @ 多只: 被 @ 的每只都执行
- @全体: 不算点名任何 bot, 维持原有抽签语义
- 没有 @: 维持原有抽签语义(全局指令抽一只 / 普通指令全执行)
- 指令正文里的 @ 参数(如 /ban @某人)不当作定向

运行: python tests/test_mention_directed.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.bot_manager import BotInstance, BotManager
from mohobot.message_handler import MessageHandler
from mohobot.models.config import BotConfig, GlobalConfig, ReplyConfig
from mohobot.models.onebot import GroupMessageEvent
from mohobot.utils.cq_code import extract_at_targets


GROUP_ID = 20002


# ── 构造 ───────────────────────────────────────────────────


class _Sock:
    async def send(self, payload: str) -> None:  # pragma: no cover - 仅满足接口
        pass


def _make_bot_manager(tmp: Path) -> BotManager:
    bm = BotManager(data_dir=str(tmp))
    for bot_id, qq in (("bot_001", 111), ("bot_002", 222), ("bot_003", 333)):
        inst = BotInstance(
            bot_id, _Sock(),
            BotConfig(bot_id=bot_id, qq=qq, nickname=bot_id),
        )
        bm._bots[bot_id] = inst
        bm.note_group_message(bot_id, GROUP_ID)
    return bm


class _WS:
    def __init__(self, bm: BotManager):
        self._bot_manager = bm
        self.sent: list[tuple] = []
        self.forwards: list[tuple] = []

    async def send_group_msg(self, bot_id, group_id, message, source="auto"):
        self.sent.append((bot_id, group_id, message))

    async def send_private_msg(self, bot_id, user_id, message, source="auto"):
        self.sent.append((bot_id, user_id, message))

    async def send_group_forward_msg(self, bot_id, group_id, nodes, **kwargs):
        self.forwards.append((bot_id, group_id, nodes))

    async def send_to_bot(self, bot_id, action, params, **kwargs):
        return {"status": "ok", "data": {}}


class _Plugins:
    """记录每个 bot 是否走到了观察钩子/拦截链。"""

    def __init__(self):
        self._plugins = []
        self.observed: list[str] = []
        self.no_prefix_allowed: list[tuple[str, bool]] = []
        self.intercepted: list[str] = []
        self.observed_reply: str | None = None

    async def collect_perception(self, bot_id, event, raw):
        return ""

    async def dispatch_observed(self, bot_id, event, raw, *, allow_no_prefix=True):
        self.observed.append(bot_id)
        self.no_prefix_allowed.append((bot_id, allow_no_prefix))
        if self.observed_reply:
            return (True, self.observed_reply)
        return (False, None)

    async def intercept(self, bot_id, event, raw):
        self.intercepted.append(bot_id)
        text = _text(event)
        if text.startswith("/help"):
            return (True, f"help from {bot_id}")
        return (False, None)


class _Context:
    async def load_context(self, *args):
        return []

    async def capture_session(self, *args):
        return {}

    async def append_context(self, *args):
        return True


class _LLM:
    def __init__(self):
        self.calls: list[str] = []

    async def chat_stream(self, **kwargs):
        self.calls.append(kwargs.get("bot_id", "?"))
        yield ("llm reply", True)


def _text(event) -> str:
    from mohobot.utils.cq_code import extract_plain_text
    return extract_plain_text(event.message)


def _event(message, *, self_id: int, mid: int = 1) -> GroupMessageEvent:
    return GroupMessageEvent.from_dict({
        "time": 1700000000,
        "self_id": self_id,
        "post_type": "message",
        "message_type": "group",
        "message_id": mid,
        "group_id": GROUP_ID,
        "user_id": 9999,
        "message": message,
        "raw_message": "",
        "sender": {"user_id": 9999, "nickname": "用户"},
    })


def _make_handler(tmp: Path, ws: _WS, plugins: _Plugins, llm: _LLM) -> MessageHandler:
    cfg = GlobalConfig(
        data_dir=str(tmp),
        reply=ReplyConfig(segment_reply=False, reply_quote=False),
        group_recent_msgs_count=0,
    )
    handler = MessageHandler(
        ws_server=ws,
        context_manager=_Context(),
        llm_service=llm,
        plugin_system=plugins,
        data_dir=str(tmp),
        reply_config=cfg.reply,
        global_config=cfg,
    )
    handler.set_interceptors([plugins])
    return handler


def _at(qq: int) -> dict:
    return {"type": "at", "data": {"qq": str(qq)}}


def _txt(text: str) -> dict:
    return {"type": "text", "data": {"text": text}}


# ── 单元: CQ 解析 ──────────────────────────────────────────


def test_extract_at_targets():
    """@ 目标解析: 数组/CQ 字符串/多个/去重/@全体/畸形输入。"""
    assert extract_at_targets([_at(111), _txt(" /help")]) == ["111"]
    assert extract_at_targets([_at(111), _at(222)]) == ["111", "222"]
    assert extract_at_targets([_at(111), _at(111)]) == ["111"], "@ 同一只两次只算一次"
    assert extract_at_targets([{"type": "at", "data": {"qq": "all"}}]) == [], "@全体不点名"
    assert extract_at_targets("​[CQ:at,qq=111] /help") == ["111"], "CQ 字符串同样可解析"
    assert extract_at_targets([_txt("无 @")]) == []
    assert extract_at_targets("") == []
    assert extract_at_targets(None) == []
    assert extract_at_targets("[CQ:at,qq=]") == [], "空 qq 忽略"
    print("[1] extract_at_targets 解析 OK")


def test_leading_at_targets():
    """开头 @ 目标: 引用/图片/空白后可出现; 正文之后的 @ 视为参数。"""
    reply = {"type": "reply", "data": {"id": "123"}}
    image = {"type": "image", "data": {"file": "x.png"}}
    msg = [reply, image, _at(111), _txt("  "), _at(222), _txt(" /help")]
    ev = _event(msg, self_id=111)
    assert MessageHandler._leading_at_targets(ev) == ["111", "222"]
    ev_arg = _event([_txt("/ban "), _at(88888), _txt(" 1h")], self_id=111)
    assert MessageHandler._leading_at_targets(ev_arg) == []
    ev_all = _event([{"type": "at", "data": {"qq": "all"}}, _txt(" /help")], self_id=111)
    assert MessageHandler._leading_at_targets(ev_all) == []
    print("[12] 开头 @ 目标解析 OK")


def test_bot_ids_for_qqs():
    """QQ → bot_id: 只返回已绑定在线的 bot; 未知 QQ / qq=0 忽略。"""
    with tempfile.TemporaryDirectory() as td:
        bm = _make_bot_manager(Path(td))
        assert bm.bot_ids_for_qqs(["111"]) == {"bot_001"}
        assert bm.bot_ids_for_qqs(["111", "333"]) == {"bot_001", "bot_003"}
        assert bm.bot_ids_for_qqs(["999"]) == set(), "未绑定 QQ 不映射"
        assert bm.bot_ids_for_qqs(["all"]) == set()
        assert bm.bot_ids_for_qqs([]) == set()
        # qq=0 表示未绑定, 不能被 @0 命中
        unbound = BotInstance(
            "bot_009", _Sock(), BotConfig(bot_id="bot_009", qq=0),
        )
        bm._bots["bot_009"] = unbound
        assert bm.bot_ids_for_qqs(["0"]) == set(), "qq=0 不应被 @ 命中"
        print("[2] bot_ids_for_qqs 映射 OK")


# ── 集成: 主链行为 ─────────────────────────────────────────


async def test_at_single_bot_only_it_responds():
    """@ 一只: 只有它执行指令, 其余 bot 完全不进入处理。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        try:
            # 同一条消息经三只 bot 各推送一次(多账号 id 不同)
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222), ("bot_003", 333))
            ):
                event = _event([_at(222), _txt(" /help")], self_id=qq, mid=100 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 100 + i,
                    "group_id": GROUP_ID, "user_id": 9999,
                    "message": [_at(222), _txt(" /help")],
                })
            assert plugins.intercepted == ["bot_002"], (
                f"只有被 @ 的 bot 执行指令, 实际: {plugins.intercepted}"
            )
            # 观察钩子对三只 bot 都运行(保留活跃记录等副作用), 但只有被 @ 的能消费
            assert sorted(plugins.observed) == ["bot_001", "bot_002", "bot_003"], (
                f"观察钩子应对所有 bot 运行, 实际: {plugins.observed}"
            )
            assert llm.calls == [], "被 @ 的 bot 命中命令, 不应进 LLM"
        finally:
            await handler.close()
        print("[3] @ 单只 → 仅它执行 OK")


async def test_at_multiple_bots_all_respond():
    """@ 多只: 被 @ 的每只都执行一次。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_at(111), _at(333), _txt(" /help")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222), ("bot_003", 333))
            ):
                event = _event(msg, self_id=qq, mid=200 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 200 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert sorted(plugins.intercepted) == ["bot_001", "bot_003"], (
                f"被 @ 的两只都应执行, 实际: {plugins.intercepted}"
            )
            # 未被 @ 的 bot 仍跑观察钩子(副作用), 但不消费、不回复
            assert "bot_002" in plugins.observed
            assert all(bot in ("bot_001", "bot_003") for bot, *_ in ws.sent), (
                f"未被 @ 的 bot 不得发送消息: {ws.sent}"
            )
        finally:
            await handler.close()
        print("[4] @ 多只 → 各自执行 OK")


async def test_at_all_keeps_lottery():
    """@全体 不算点名: 维持原有抽签语义(全局指令只由抽中的一只回复)。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        bm.pick_bot_for_group = lambda gid, mid=None: "bot_002"  # 固定抽签结果
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [{"type": "at", "data": {"qq": "all"}}, _txt(" /help")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222), ("bot_003", 333))
            ):
                event = _event(msg, self_id=qq, mid=300 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 300 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert plugins.intercepted == ["bot_002"], (
                f"@全体 应走抽签, 实际: {plugins.intercepted}"
            )
        finally:
            await handler.close()
        print("[5] @全体 → 仍走抽签 OK")


async def test_no_at_keeps_lottery():
    """没有 @: 全局指令仍只由抽中的一只执行(回归保护)。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        bm.pick_bot_for_group = lambda gid, mid=None: "bot_003"
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_txt("/help")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222), ("bot_003", 333))
            ):
                event = _event(msg, self_id=qq, mid=400 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 400 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert plugins.intercepted == ["bot_003"], (
                f"无 @ 应走抽签, 实际: {plugins.intercepted}"
            )
        finally:
            await handler.close()
        print("[6] 无 @ → 仍走抽签 OK")


async def test_at_bot_skips_observer_for_others():
    """@ 了 A 时, B 的观察钩子仍运行(保留副作用), 但不得消费消息。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        plugins.observed_reply = "observer consumed"
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_at(111), _txt(" 某个关键词")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222))
            ):
                event = _event(msg, self_id=qq, mid=500 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 500 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            # 两只都跑观察钩子(活跃记录等副作用不能丢), 但只有被 @ 的能消费
            assert sorted(plugins.observed) == ["bot_001", "bot_002"], (
                f"观察钩子应对所有 bot 运行以保留副作用, 实际: {plugins.observed}"
            )
            assert all(bot == "bot_001" for bot, *_ in ws.sent), (
                f"未被 @ 的 bot 不得发送任何消息: {ws.sent}"
            )
        finally:
            await handler.close()
        print("[7] @ A → B 的观察钩子运行但不消费 OK")


async def test_at_bot_bypasses_merged_reply():
    """@ 具体 bot 时不合并转发, 由被 @ 的 bot 各自正常回复。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_at(111), _txt(" 赞我")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222))
            ):
                event = _event(msg, self_id=qq, mid=600 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 600 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert ws.forwards == [], f"@ 定向不应产生合并转发: {ws.forwards}"
            # 观察钩子对两只都运行(副作用), 但只有被 @ 的继续往下走
            assert sorted(plugins.observed) == ["bot_001", "bot_002"]
        finally:
            await handler.close()
        print("[8] @ 定向绕过合并回复 OK")


async def test_mention_external_qq_restricts_command():
    """@ 了 Mohobot 之外的 QQ(其他框架 bot/成员)时, 所有本框架 bot 都静默。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        bm.pick_bot_for_group = lambda gid, mid=None: "bot_001"  # 固定抽签
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_at(88888), _txt(" /help")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222))
            ):
                event = _event(msg, self_id=qq, mid=700 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 700 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert plugins.intercepted == [], (
                f"@ 外部 QQ 时本框架 bot 不应执行命令, 实际: {plugins.intercepted}"
            )
            assert ws.sent == []
            assert llm.calls == []
            # 观察钩子仍运行保留活跃记录等副作用
            assert sorted(plugins.observed) == ["bot_001", "bot_002"]
        finally:
            await handler.close()
        print("[9] @ 外部 QQ 定向跳过命令 OK")


async def test_external_mention_blocks_merged_and_observer_reply():
    """开头 @ 外部 QQ 时, 合并回复/观察钩子消费/普通指令都不执行。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        bm.pick_bot_for_group = lambda gid, mid=None: "bot_001"
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        plugins.observed_reply = "observer reply"
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_at(88888), _txt(" 赞我")]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222))
            ):
                event = _event(msg, self_id=qq, mid=800 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 800 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert plugins.observed == ["bot_001", "bot_002"]
            assert plugins.no_prefix_allowed == [("bot_001", False), ("bot_002", False)]
            assert plugins.intercepted == []
            assert ws.sent == []
            assert ws.forwards == []
            assert llm.calls == []
        finally:
            await handler.close()
        print("[10] @ 外部 QQ 不触发合并回复/观察消费/普通指令 OK")


async def test_directed_external_mention_preserves_observation_but_skips_plugin_command():
    """Real PluginSystem observer hooks run, but no-prefix side effects are target-only."""
    from mohobot.interceptors.plugin_system import PluginSystem

    calls: list[tuple[str, str]] = []

    class ProbePlugin:
        no_prefix_triggers = {"answer"}

        async def on_message_observed(self, bot_id, event, raw):
            calls.append(("observe", bot_id))
            return (False, None)

        async def on_message(self, bot_id, event, raw):
            calls.append(("command", bot_id))
            return (False, None)

    with tempfile.TemporaryDirectory() as td:
        system = PluginSystem(str(Path(td) / "plugins"), str(Path(td) / "data"))
        system._plugins.append({
            "name": "probe", "instance": ProbePlugin(),
            "enabled": True, "loaded": True, "_ready": True,
        })
        event = _event([_txt("answer")], self_id=111)
        observed, response = await system.dispatch_observed(
            "bot_001", event, {}, allow_no_prefix=False,
        )
        assert (observed, response) == (False, None)
        assert calls == [("observe", "bot_001")]
        await system.dispatch_observed("bot_001", event, {}, allow_no_prefix=True)
        assert calls == [
            ("observe", "bot_001"),
            ("observe", "bot_001"),
            ("command", "bot_001"),
        ]
        await system.shutdown_plugins()


async def test_real_plugin_no_prefix_respects_target_and_legacy_cases():
    """Real PluginSystem gates side-effecting no-prefix callbacks by leading @."""
    from mohobot.interceptors.plugin_system import PluginSystem

    async def run_case(message, *, global_trigger=False):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bm = _make_bot_manager(tmp)
            ws = _WS(bm)
            observed: list[str] = []
            callbacks: list[str] = []

            class ProbePlugin:
                no_prefix_triggers = {"answer"}

                async def on_message_observed(self, bot_id, event, raw):
                    observed.append(bot_id)
                    return (False, None)

                async def on_message(self, bot_id, event, raw):
                    callbacks.append(bot_id)
                    await ws.send_group_msg(bot_id, event.group_id, "plugin side effect")
                    return (True, None)

            ProbePlugin.global_triggers = {"answer"} if global_trigger else set()
            system = PluginSystem(str(tmp / "plugins"), str(tmp / "data"))
            system.set_runtime_refs(ws_server=ws, bot_manager=bm)
            system._plugins.append({
                "name": "probe", "instance": ProbePlugin(),
                "enabled": True, "loaded": True, "_ready": True,
            })
            handler = _make_handler(tmp, ws, system, _LLM())
            try:
                for i, (bot_id, qq) in enumerate(
                    (("bot_001", 111), ("bot_002", 222), ("bot_003", 333))
                ):
                    event = _event(message, self_id=qq, mid=1000 + i)
                    await handler.handle_event(bot_id, event, {
                        "time": 1700000000, "self_id": qq, "post_type": "message",
                        "message_type": "group", "message_id": 1000 + i,
                        "group_id": GROUP_ID, "user_id": 9999, "message": message,
                    })
            finally:
                await handler.close()
                await system.shutdown_plugins()
            return observed, callbacks, ws.sent

    observed, callbacks, sent = await run_case([_at(88888), _txt(" answer")])
    assert observed == ["bot_001", "bot_002", "bot_003"]
    assert callbacks == [] and sent == [], (callbacks, sent)

    observed, callbacks, sent = await run_case([_at(222), _txt(" answer")])
    assert observed == ["bot_001", "bot_002", "bot_003"]
    assert callbacks == ["bot_002"] and [item[0] for item in sent] == ["bot_002"]

    observed, callbacks, sent = await run_case(
        [_at(88888), _txt(" answer")], global_trigger=True,
    )
    assert observed == ["bot_001", "bot_002", "bot_003"]
    assert callbacks == [] and sent == [], (callbacks, sent)

    # @all and no @ preserve non-global all-bot and global one-bot semantics.
    for message, global_trigger, expected_count in (
        ([{"type": "at", "data": {"qq": "all"}}, _txt(" answer")], False, 3),
        ([_txt("answer")], False, 3),
        ([{"type": "at", "data": {"qq": "all"}}, _txt(" answer")], True, 1),
        ([_txt("answer")], True, 1),
        ([_txt("answer "), _at(88888)], False, 3),
    ):
        observed, callbacks, sent = await run_case(message, global_trigger=global_trigger)
        assert observed == ["bot_001", "bot_002", "bot_003"]
        assert len(callbacks) == expected_count, (message, callbacks)
        assert [item[0] for item in sent] == callbacks


async def test_command_argument_at_not_treated_as_directed():
    """指令正文里的 @ 是参数(如 /ban @某人), 不把整条指令定向到该 QQ。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bm = _make_bot_manager(tmp)
        bm.pick_bot_for_group = lambda gid, mid=None: "bot_001"
        ws, plugins, llm = _WS(bm), _Plugins(), _LLM()
        handler = _make_handler(tmp, ws, plugins, llm)
        msg = [_txt("/help "), _at(88888)]
        try:
            for i, (bot_id, qq) in enumerate(
                (("bot_001", 111), ("bot_002", 222))
            ):
                event = _event(msg, self_id=qq, mid=900 + i)
                await handler.handle_event(bot_id, event, {
                    "time": 1700000000, "self_id": qq, "post_type": "message",
                    "message_type": "group", "message_id": 900 + i,
                    "group_id": GROUP_ID, "user_id": 9999, "message": msg,
                })
            assert plugins.intercepted == ["bot_001"], plugins.intercepted
            assert ws.sent, "被抽中的 bot 应正常回复 /help"
        finally:
            await handler.close()
        print("[11] 指令参数里的 @ 不当作定向 OK")


if __name__ == "__main__":
    _failed = 0
    for _name, _fn in sorted(globals().items()):
        if not _name.startswith("test_") or not callable(_fn):
            continue
        try:
            if asyncio.iscoroutinefunction(_fn):
                asyncio.run(_fn())
            else:
                _fn()
            print(f"PASS {_name}")
        except Exception as e:  # noqa: BLE001
            _failed += 1
            print(f"FAIL {_name}: {e}")
            import traceback
            traceback.print_exc()
    print("---")
    assert _failed == 0, f"{_failed} 个测试失败"
    print("ALL MENTION-DIRECTED TESTS PASSED")
