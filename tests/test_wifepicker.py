"""wifepicker 抽老婆插件测试:
1. 插件加载 + schema + 数据存储(合并 JSON)
2. 活跃池记录(观察钩子) + 每日次数限制
3. /今日老婆 抽取(群成员过滤 + 头像)
4. /强娶 冷却 + @ 解析 + 排除列表
5. 求婚交互: 发起 → 同意 → 双方记录+冷却; 拒绝 → 强娶确认
6. 管理员命令门控
7. 关键词触发开关 + 匹配模式
8. 关系图文本降级(无 playwright)
9. 观察钩子不消费普通消息
"""

import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "plugins" / "wifepicker"
sys.path.insert(0, str(ROOT))
# Make wifepicker_core available on every worker without shadowing root main.py.
sys.path.append(str(PLUGIN_DIR))

from mohobot.models.onebot import GroupMessageEvent, PrivateMessageEvent, Sender

BOT = "bot_001"
GROUP = "888888"


async def _async_false():
    return False
MEMBERS = [
    {"user_id": 1001, "card": "阿绫", "nickname": "luo"},
    {"user_id": 1002, "card": "天依", "nickname": "tian"},
    {"user_id": 1003, "card": "", "nickname": "墨清弦"},
]


class FakeWS:
    """mock ws_server: 记录发送 + mock API 响应。"""

    def __init__(self):
        self.sent = []
        self.sent_images = []
        self.bot_qq = 1000

    async def send_to_bot(self, bot_id, action, params, wait_response=False, timeout=10.0):
        if action == "get_group_member_list":
            return {"status": "ok", "retcode": 0, "data": MEMBERS}
        if action == "get_group_info":
            return {"status": "ok", "retcode": 0, "data": {"group_name": "测试群"}}
        return {"status": "ok", "retcode": 0, "data": {}}

    async def send_group_msg(self, bot_id, group_id, message, source: str = "auto"):
        self.sent.append(("group", group_id, message))

    async def send_private_msg(self, bot_id, user_id, message, source: str = "auto"):
        self.sent.append(("private", user_id, message))

    async def send_image(self, bot_id, chat_type, chat_id, image_path):
        self.sent_images.append((chat_type, chat_id, image_path))


def make_group_event(user_id, text, self_id=1000):
    return GroupMessageEvent(
        time=0, self_id=self_id, post_type="message", message_type="group",
        message_id=1, user_id=user_id, group_id=int(GROUP),
        sender=Sender(user_id=user_id),
        message=[{"type": "text", "data": {"text": text}}],
    )


def make_group_event_with_at(user_id, text, at_qq):
    return GroupMessageEvent(
        time=0, self_id=1000, post_type="message", message_type="group",
        message_id=1, user_id=user_id, group_id=int(GROUP),
        sender=Sender(user_id=user_id),
        message=[
            {"type": "text", "data": {"text": text}},
            {"type": "at", "data": {"qq": str(at_qq)}},
        ],
    )


def _load_plugin_main():
    spec = importlib.util.spec_from_file_location("wifepicker_plugin_test_main", PLUGIN_DIR / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def make_plugin(tmp, config_extra=None):
    inst = _load_plugin_main().Plugin()
    inst.__class__.inject_ws_server(FakeWS())
    inst.__class__.inject_data_dir(tmp)
    inst.__class__.inject_admin_ids(["1001"])
    base = {
        "daily_limit": 1,
        "force_marry_cd": 3,
        "propose_cooldown_minutes": 60,
        "max_records": 500,
        "active_user_days": 30,
        "excluded_users": [],
        "force_marry_excluded_users": [],
        "keyword_trigger_enabled": False,
        "keyword_trigger_mode": "exact",
        "allow_marry_bot": False,
        "at_waifu": False,
        "auto_set_other_half": False,
        "whitelist_groups": [],
        "blacklist_groups": [],
        "iterations": 140,
    }
    base.update(config_extra or {})
    inst.plugin_config = base
    return inst


async def test_load_and_store() -> None:
    """插件加载 + 合并 JSON 数据初始化。"""
    from mohobot.interceptors.plugin_system import PluginSystem

    tmp = tempfile.mkdtemp(prefix="wife_")
    ps = PluginSystem(plugins_dir="plugins", data_dir=tmp)
    ps.set_admin_ids([1001])
    await ps.load_plugins()
    meta = next(m for m in ps._plugins if m["name"] == "wifepicker")
    assert meta["loaded"] is True, meta.get("error")

    schema = meta["config_schema"]
    assert schema["daily_limit"]["default"] == 1
    assert schema["propose_cooldown_minutes"]["default"] == 60

    inst = meta["instance"]
    assert set(inst.store.data.keys()) == {
        "records", "active_users", "forced_marriage", "marriage_actions", "rbq_stats",
    }
    # 存档生成
    archive = Path(tmp) / "plugins_config" / "wifepicker.json"
    assert archive.exists()
    await ps.shutdown_plugins()
    print("[1] 插件加载 + schema + 数据初始化 OK")


async def test_observe_records_active_and_passthrough() -> None:
    """观察钩子: 记录活跃但不消费普通消息。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    ev = make_group_event(2001, "大家好啊")
    handled, reply = await inst.on_message_observed(BOT, ev, {})
    assert handled is False and reply is None, "普通消息不应被消费"
    assert inst.store.active_users[GROUP]["2001"] > 0, "应记录活跃"

    # 机器人自己/ID 0 不入池
    ev2 = make_group_event(1000, "hi", self_id=1000)
    await inst.on_message_observed(BOT, ev2, {})
    assert "1000" not in inst.store.active_users[GROUP]
    print("[2] 观察钩子活跃记录 + 普通消息透传 OK")


async def test_draw_wife_daily_limit() -> None:
    """/今日老婆: 抽取 + 每日次数限制 + 头像。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 活跃池: 1001/1002/1003 发言
    for uid in (1001, 1002, 1003):
        ev = make_group_event(uid, "发言")
        await inst.on_message_observed(BOT, ev, {})

    # user 2001 抽老婆
    ev = make_group_event(2001, "/今日老婆")
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled is True
    assert isinstance(reply, list), f"应返回消息段列表: {reply}"
    text = "".join(s.get("data", {}).get("text", "") for s in reply if s["type"] == "text")
    assert "你的今日老婆是" in text, text
    # 头像图片段
    images = [s for s in reply if s["type"] == "image"]
    assert images and "q4.qlogo.cn" in images[0]["data"]["file"]

    # 记录已保存(抽取者记录)
    assert len(inst.store.records["groups"][GROUP]["records"]) == 1

    # 同一用户再抽 → 达上限提示
    ev2 = make_group_event(2001, "/今日老婆")
    handled2, reply2 = await inst.on_message(BOT, ev2, {})
    assert handled2 and isinstance(reply2, list)
    text2 = "".join(s.get("data", {}).get("text", "") for s in reply2 if s["type"] == "text")
    assert "已经有老婆了" in text2, text2
    print("[3] 抽取 + 每日限制 + 头像 OK")


async def test_force_marry() -> None:
    """/强娶: @ 解析 + 冷却 + 排除列表。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 强娶 @1002(非管理员用户 2001)
    ev = make_group_event_with_at(2001, "/强娶", 1002)
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled is True
    text = "".join(s.get("data", {}).get("text", "") for s in reply if s["type"] == "text")
    assert "强娶了" in text and "天依" in text, text
    assert len(inst.store.records["groups"][GROUP]["records"]) == 1
    assert inst.store.rbq_stats[GROUP]["1002"], "rbq 统计应记录"

    # 立即再强娶 → 冷却
    ev2 = make_group_event_with_at(2001, "/强娶", 1003)
    handled2, reply2 = await inst.on_message(BOT, ev2, {})
    text2 = reply2 if isinstance(reply2, str) else ""
    assert "强娶过" in text2, text2

    # 娶自己(新用户 3001, 无冷却)
    ev3 = make_group_event_with_at(3001, "/强娶", 3001)
    _, reply3 = await inst.on_message(BOT, ev3, {})
    assert "不能娶自己" in (reply3 or "")

    # 排除列表(新用户 4001, 无冷却)
    inst.plugin_config["force_marry_excluded_users"] = ["1002"]
    ev4 = make_group_event_with_at(4001, "/强娶", 1002)
    _, reply4 = await inst.on_message(BOT, ev4, {})
    assert "排除列表" in (reply4 or "")
    print("[4] 强娶 + 冷却 + 排除 OK")


async def test_propose_flow() -> None:
    """求婚: 发起 → 同意 → 双方记录 + 冷却。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 2001 向 1002 求婚
    ev = make_group_event_with_at(2001, "/求婚", 1002)
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled and "发起了求婚" in reply, reply
    assert GROUP in inst._propose_requests and "1002" in inst._propose_requests[GROUP]

    # 1002 回复"同意"(观察钩子捕获, 无需 @)
    ev2 = make_group_event(1002, "同意")
    handled2, reply2 = await inst.on_message_observed(BOT, ev2, {})
    assert handled2 is True, "同意应被消费"
    assert "结为夫妻" in reply2, reply2
    # 双方都有记录
    recs = inst.store.records["groups"][GROUP]["records"]
    uids = {r["user_id"] for r in recs}
    assert uids == {"2001", "1002"}
    # 双方都在求婚冷却中
    assert inst.store.marriage_actions[GROUP].get("2001")
    assert inst.store.marriage_actions[GROUP].get("1002")
    # 请求已清除
    assert not inst._propose_requests.get(GROUP)
    print("[5] 求婚发起→同意→记录+冷却 OK")


async def test_propose_refuse_then_force() -> None:
    """求婚: 拒绝 → 强娶确认 → 强娶。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 2001 向 1002 求婚
    ev = make_group_event_with_at(2001, "/求婚", 1002)
    await inst.on_message(BOT, ev, {})

    # 1002 拒绝 → 确认强娶提示
    ev2 = make_group_event(1002, "拒绝")
    handled2, reply2 = await inst.on_message_observed(BOT, ev2, {})
    assert handled2 and "强娶" in str(reply2), reply2
    assert GROUP in inst._force_confirm_requests and "2001" in inst._force_confirm_requests[GROUP]

    # 2001 回复"是" → 执行强娶(目标 1002)
    ev3 = make_group_event(2001, "是")
    handled3, reply3 = await inst.on_message_observed(BOT, ev3, {})
    assert handled3 is True, "强娶确认应被消费"
    text3 = "".join(s.get("data", {}).get("text", "") for s in reply3) if isinstance(reply3, list) else str(reply3)
    assert "强娶了" in text3, text3
    recs = inst.store.records["groups"][GROUP]["records"]
    assert recs[0]["wife_id"] == "1002"
    assert not inst._force_confirm_requests.get(GROUP)
    print("[6] 求婚拒绝→强娶确认 OK")


async def test_admin_commands() -> None:
    """管理员命令门控。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 非管理员 → 拒绝
    ev = make_group_event(2001, "/重置记录")
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled and "没有权限" in reply

    # 管理员 1001 → 执行
    ev2 = make_group_event(1001, "/重置记录")
    handled2, reply2 = await inst.on_message(BOT, ev2, {})
    assert handled2 and "已重置" in reply2
    assert inst.store.records["groups"] == {}

    # 重置强娶时间(空群 → 提示)
    ev3 = make_group_event(1001, "/重置强娶时间")
    _, reply3 = await inst.on_message(BOT, ev3, {})
    assert "没有人在冷却" in reply3

    # 未知 / 命令不消费
    ev4 = make_group_event(1001, "/不存在命令")
    handled4, _ = await inst.on_message(BOT, ev4, {})
    assert handled4 is False
    print("[7] 管理员命令门控 OK")


async def test_keyword_trigger() -> None:
    """关键词触发开关 + 匹配模式。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp, {"keyword_trigger_enabled": True})

    for uid in (1001, 1002, 1003):
        await inst.on_message_observed(BOT, make_group_event(uid, "发言"), {})

    # 直接发 jrlp(无 / 前缀) → 触发抽老婆
    ev = make_group_event(2001, "jrlp")
    handled, reply = await inst.on_message_observed(BOT, ev, {})
    assert handled is True, "关键词应触发"
    assert isinstance(reply, list)

    # 中文关键词
    ev2 = make_group_event(2001, "抽老婆")
    handled2, reply2 = await inst.on_message_observed(BOT, ev2, {})
    assert handled2 and "已经有老婆了" in str(reply2)

    # 开关关闭 → 不触发
    inst.plugin_config["keyword_trigger_enabled"] = False
    ev3 = make_group_event(2001, "jrlp")
    handled3, _ = await inst.on_message_observed(BOT, ev3, {})
    assert handled3 is False
    print("[8] 关键词触发 OK")


async def test_graph_text_fallback() -> None:
    """关系图: 无记录提示 + 文本降级(无 playwright 环境)。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 无记录
    ev = make_group_event(2001, "/关系图")
    _, reply = await inst.on_message(BOT, ev, {})
    assert "还没有任何老婆记录" in reply

    # 造两条记录
    recs = inst.store.records.setdefault("groups", {}).setdefault(GROUP, {}).setdefault("records", [])
    recs.append({"user_id": "2001", "wife_id": "1002", "wife_name": "天依", "timestamp": "2026-08-09T12:00:00", "forced": True})
    recs.append({"user_id": "2002", "wife_id": "1003", "wife_name": "墨清弦", "timestamp": "2026-08-09T12:01:00"})
    await inst.store.flush(force=True)

    ev2 = make_group_event(2001, "/关系图")
    _, reply2 = await inst.on_message(BOT, ev2, {})
    # 无 playwright → 文本降级
    from wifepicker_core.renderer import available
    if not available():
        assert isinstance(reply2, str) and "文本版" in reply2, reply2
        assert "天依" in reply2 and "强娶" in reply2
    print("[9] 关系图文本降级 OK")


async def test_propose_private_rejected() -> None:
    """私聊不发求婚。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    ev = PrivateMessageEvent(
        time=0, self_id=1000, post_type="message", message_type="private",
        message_id=1, user_id=2001, sender=Sender(user_id=2001),
        message=[{"type": "text", "data": {"text": "/求婚 @1002"}}],
    )
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled and "群聊" in reply
    print("[10] 私聊求婚拒绝 OK")


async def test_graph_render_path() -> None:
    """关系图渲染路径: mock renderer 成功 → send_image; 失败 → 文本降级。"""
    from wifepicker_core.command import relationdiagram as rd_mod

    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 先初始化今日记录结构(date 为空时 ensure_today_records 会重置)
    from datetime import datetime as _dt
    inst.store.records["date"] = _dt.now().strftime("%Y-%m-%d")
    recs = inst.store.records.setdefault("groups", {}).setdefault(GROUP, {}).setdefault("records", [])
    recs.append({"user_id": "2001", "wife_id": "1002", "wife_name": "天依",
                 "timestamp": "2026-08-09T12:00:00", "forced": True})
    await inst.store.flush(force=True)

    # 渲染成功 → send_image 被调用, 返回 None
    async def fake_render_png(html, out, **kw):
        Path(out).write_bytes(b"PNGDATA")
        return True

    orig_available, orig_render = rd_mod.available, rd_mod.render_png
    rd_mod.available = lambda: True
    rd_mod.render_png = fake_render_png
    try:
        ev = make_group_event(2001, "/关系图")
        handled, reply = await inst.on_message(BOT, ev, {})
        assert handled is True
        assert reply is None, f"渲染成功应无文本回复: {reply}"
        assert inst._ws_server.sent_images, "应发送图片"
        chat_type, chat_id, img_path = inst._ws_server.sent_images[-1]
        assert chat_type == "group" and str(chat_id) == GROUP
        assert Path(img_path).exists() and Path(img_path).read_bytes() == b"PNGDATA"

        # 渲染失败 → 文本降级
        inst._ws_server.sent_images.clear()
        rd_mod.render_png = lambda html, out, **kw: _async_false()
        ev2 = make_group_event(2001, "/关系图")
        _, reply2 = await inst.on_message(BOT, ev2, {})
        assert isinstance(reply2, str) and "文本版" in reply2
    finally:
        rd_mod.available, rd_mod.render_png = orig_available, orig_render
    print("[12] 关系图渲染路径(成功发图/失败降级) OK")


async def test_concurrent_commands() -> None:
    """6 用户并发抽老婆/强娶 — 不丢记录不崩溃。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    # 活跃池(6 个候选)
    for uid in (1001, 1002, 1003, 5001, 5002, 5003):
        await inst.on_message_observed(BOT, make_group_event(uid, "发言"), {})

    async def draw(i: int) -> None:
        uid = 7000 + i
        ev = make_group_event(uid, "/今日老婆")
        handled, reply = await inst.on_message(BOT, ev, {})
        assert handled is True
        return uid

    async def marry(i: int) -> None:
        uid = 8000 + i
        target = 1001 + i % 3
        ev = make_group_event_with_at(uid, "/强娶", target)
        handled, reply = await inst.on_message(BOT, ev, {})
        assert handled is True
        text = "".join(s.get("data", {}).get("text", "") for s in reply) if isinstance(reply, list) else str(reply)
        assert "强娶了" in text, f"用户{uid} 强娶失败: {text}"
        return uid

    results = await asyncio.gather(
        *[draw(i) for i in range(6)],
        *[marry(i) for i in range(6)],
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, Exception)]
    assert not errors, f"并发异常: {errors}"

    # 6 人抽取记录 + 6 人强娶记录, 无丢失
    recs = inst.store.records["groups"][GROUP]["records"]
    assert len(recs) == 12, f"应 12 条记录, 实际 {len(recs)}"
    draw_uids = {str(r["user_id"]) for r in recs if r.get("forced")}
    marry_uids = {str(r["user_id"]) for r in recs if not r.get("forced")}
    assert len(draw_uids) == 6 and len(marry_uids) == 6, f"记录错乱: {recs}"
    # 数据落盘且合法
    saved = json.loads((Path(tmp) / "plugins_data" / "wifepicker" / "data.json").read_text(encoding="utf-8"))
    assert len(saved["records"]["groups"][GROUP]["records"]) == 12
    print("[11] 6 bot 并发抽老婆/强娶 OK")


async def test_jrlp_command_alias() -> None:
    """/jrlp 英文缩写命令可解析(拦截链插件优先后生效)。"""
    tmp = tempfile.mkdtemp(prefix="wife_")
    inst = await make_plugin(tmp)

    for uid in (1001, 1002, 1003, 2001):
        await inst.on_message_observed(BOT, make_group_event(uid, "发言"), {})

    # /jrlp → 抽老婆
    ev = make_group_event(2001, "/jrlp")
    handled, reply = await inst.on_message(BOT, ev, {})
    assert handled is True, "/jrlp 应被插件消费"
    assert isinstance(reply, list) and "你的今日老婆是" in "".join(
        s.get("data", {}).get("text", "") for s in reply if s["type"] == "text"
    )

    # 拦截链顺序: 插件在 command_handler 之前(模拟 main.py 顺序)
    from mohobot.interceptors.command_handler import CommandHandler
    from mohobot.context_manager import ContextManager
    from mohobot.models.config import ReplyConfig
    from mohobot.message_handler import MessageHandler

    class FakePlugins2:
        async def dispatch_observed(self, *a, **kw):
            return (False, None)

    from mohobot.bot_manager import BotManager as _BM
    inst._ws_server._bot_manager = _BM(data_dir=tempfile.mkdtemp(prefix="jr_"))

    handler = MessageHandler(
        ws_server=inst._ws_server,
        context_manager=ContextManager(data_dir=tempfile.mkdtemp()),
        llm_service=None,
        plugin_system=FakePlugins2(),
        data_dir=tempfile.mkdtemp(),
        reply_config=ReplyConfig(stream=False),
    )
    cmd = CommandHandler(
        context_manager=handler._ctx_mgr, llm_service=None,
        ws_server=inst._ws_server, plugin_system=None,
    )
    # 新顺序: [ban, plugin, command, keyword] — 插件先于 command
    from mohobot.interceptors.plugin_system import PluginSystem
    ps = PluginSystem(plugins_dir="plugins", data_dir=tempfile.mkdtemp(prefix="jps_"))
    ps._plugins = [{"name": "wifepicker", "enabled": True, "loaded": True, "instance": inst}]
    handler.set_interceptors([ps, cmd])
    # 新用户 3001 触发 /jrlp → 插件(先于 command_handler)消费并发送回复
    # (插件 bind_bots=["bot_001"], 用绑定内的 bot id)
    await handler._handle_message("bot_001", make_group_event(3001, "/jrlp"), {})
    assert inst._ws_server.sent, "插件应消费 /jrlp 并发送回复"
    sent_text = "".join(
        s.get("data", {}).get("text", "") for s in inst._ws_server.sent[-1][2]
        if s.get("type") == "text"
    ) if isinstance(inst._ws_server.sent[-1][2], list) else ""
    assert "你的今日老婆是" in sent_text, sent_text
    print("[13] /jrlp 别名解析(插件优先) OK")


async def test_global_triggers_declared() -> None:
    """抽老婆插件声明全部命令/别名为全局指令(群内多 bot 只由随机选中的一个 bot 回复)。"""
    from main import MohobotApplication

    host_main = sys.modules["main"]
    module = _load_plugin_main()
    assert sys.modules["main"] is host_main
    assert host_main.MohobotApplication is MohobotApplication
    gt = module.Plugin.global_triggers
    assert gt == set(module.COMMANDS), "global_triggers 应包含全部命令与别名"
    for cmd in ("今日老婆", "抽老婆", "jrlp", "强娶", "qiangqu", "求婚", "qh",
                "关系图", "gxt", "重置记录", "czjl"):
        assert cmd in gt, cmd
    print("[14] global_triggers 声明 OK")


async def test_keyword_trigger_chosen_bot_only() -> None:
    """无前缀关键词触发(观察钩子): 群内多 bot 时只有随机选中的一个 bot 处理。"""
    import tempfile as _t
    from mohobot.bot_manager import BotManager, BotInstance
    from mohobot.models.config import BotConfig

    tmp = _t.mkdtemp(prefix="kmb_")
    inst = await make_plugin(tmp, config_extra={
        "keyword_trigger_enabled": True,
        "keyword_trigger_mode": "exact",
        "daily_limit": 99,
    })
    # 群内两个 bot(测试固定随机选中 bot_001)
    bm = BotManager(data_dir=_t.mkdtemp())
    bm._bots["bot_001"] = BotInstance("bot_001", None, BotConfig(qq=1000))
    bm._bots["bot_002"] = BotInstance("bot_002", None, BotConfig(qq=2000))
    bm.note_group_message("bot_001", GROUP)
    bm.note_group_message("bot_002", GROUP)
    inst._ws_server._bot_manager = bm
    bm.pick_bot_for_group = lambda gid, mid=None: "bot_001"

    ev = make_group_event(2001, "抽老婆")
    # 先记录活跃成员(观察钩子; 需在 FakeWS 群成员 MEMBERS=1001-1003 内)
    for uid in (1001, 1002, 1003):
        await inst.on_message_observed("bot_001", make_group_event(uid, "发言"), {})
    # 选中 bot(bot_001) → 触发
    handled, reply = await inst.on_message_observed("bot_001", ev, {})
    assert handled and reply and "今日老婆" in str(reply), reply
    # 非选中 bot(bot_002) → 不触发
    inst._ws_server.sent.clear()
    handled2, reply2 = await inst.on_message_observed("bot_002", ev, {})
    assert not handled2, "非选中 bot 不应触发关键词"
    # 求婚回复仍由发起 bot 处理(不受去重影响): 无等待状态 → 不消费
    handled3, _ = await inst.on_message_observed("bot_002", make_group_event(3002, "同意"), {})
    assert not handled3
    print("[15] 关键词触发选中 bot OK")


def test_renderer_resource_url_allowlist() -> None:
    """渲染器只允许本地 scheme 与固定 HTTPS 头像源。"""
    from wifepicker_core.renderer import _is_allowed_resource_url

    for url in (
        "about:blank",
        "data:text/plain,ok",
        "blob:https://example.invalid/id",
        "https://q4.qlogo.cn/headimg_dl?dst_uin=1001&spec=100",
        "https://q4.qlogo.cn:443/headimg_dl?dst_uin=1001",
    ):
        assert _is_allowed_resource_url(url), url

    for url in (
        "http://q4.qlogo.cn/headimg_dl?dst_uin=1001",
        "https://q4.qlogo.cn:444/headimg_dl?dst_uin=1001",
        "https://@q4.qlogo.cn/headimg_dl?dst_uin=1001",
        "https://user@q4.qlogo.cn/headimg_dl?dst_uin=1001",
        "https://user:pass@q4.qlogo.cn/headimg_dl?dst_uin=1001",
        "https://q4.qlogo.cn.evil.example/headimg_dl?dst_uin=1001",
        "https://evil.example/?next=q4.qlogo.cn",
        "javascript:alert(1)",
        "file:///tmp/local.html",
    ):
        assert not _is_allowed_resource_url(url), url
    print("[16] renderer URL 白名单 OK")


async def test_renderer_redirects_fail_closed() -> None:
    """远端头像仅获取一跳；任何 3xx 都中止，不能交回 Chromium 跟随。"""
    from types import SimpleNamespace
    from wifepicker_core.renderer import _route_request

    class FakeResponse:
        def __init__(self, status, url):
            self.status = status
            self.url = url

    class FakeRoute:
        def __init__(self, url, status=200, *, response_url=None, fetch_error=None):
            self.request = SimpleNamespace(url=url)
            self.status = status
            self.response_url = response_url or url
            self.fetch_error = fetch_error
            self.actions = []
            self.fetch_kwargs = None

        async def continue_(self):
            self.actions.append("continue")

        async def abort(self):
            self.actions.append("abort")

        async def fetch(self, **kwargs):
            self.actions.append("fetch")
            self.fetch_kwargs = kwargs
            if self.fetch_error is not None:
                raise self.fetch_error
            return FakeResponse(self.status, self.response_url)

        async def fulfill(self, **kwargs):
            self.actions.append("fulfill")
            self.fulfill_kwargs = kwargs

    local = FakeRoute("data:text/plain,ok")
    await _route_request(local)
    assert local.actions == ["continue"]

    blocked = FakeRoute("http://q4.qlogo.cn/headimg_dl?dst_uin=1001")
    await _route_request(blocked)
    assert blocked.actions == ["abort"]

    ok = FakeRoute("https://q4.qlogo.cn/headimg_dl?dst_uin=1001", status=200)
    await _route_request(ok)
    assert ok.actions == ["fetch", "fulfill"]
    assert ok.fetch_kwargs == {"max_redirects": 0}

    for status in (301, 302, 303, 307, 308):
        redirected = FakeRoute(
            "https://q4.qlogo.cn/headimg_dl?dst_uin=1001",
            status=status,
        )
        await _route_request(redirected)
        assert redirected.actions == ["fetch", "abort"], status
        assert redirected.fetch_kwargs == {"max_redirects": 0}

    for final_url in (
        "http://q4.qlogo.cn/headimg_dl?dst_uin=1001",
        "https://q4.qlogo.cn:444/headimg_dl?dst_uin=1001",
        "https://evil.example/avatar.png",
    ):
        redirected_final = FakeRoute(
            "https://q4.qlogo.cn/headimg_dl?dst_uin=1001",
            status=200,
            response_url=final_url,
        )
        await _route_request(redirected_final)
        assert redirected_final.actions == ["fetch", "abort"], final_url

    failed = FakeRoute(
        "https://q4.qlogo.cn/headimg_dl?dst_uin=1001",
        fetch_error=RuntimeError("network failed"),
    )
    await _route_request(failed)
    assert failed.actions == ["fetch", "abort"]
    print("[17] renderer 远端重定向失败关闭 OK")


async def test_renderer_timeouts_and_page_cleanup() -> None:
    """不依赖 Playwright 验证路由、显式超时与整体超时后的页面关闭。"""
    from wifepicker_core import renderer as renderer_mod

    class FakePage:
        def __init__(self, *, stall=False, wait_js_timeout=False):
            self.stall = stall
            self.wait_js_timeout = wait_js_timeout
            self.closed = False
            self.route_args = None
            self.set_content_kwargs = None
            self.wait_for_function_kwargs = None
            self.screenshot_kwargs = None

        async def route(self, pattern, handler):
            self.route_args = (pattern, handler)

        async def set_content(self, html, **kwargs):
            self.set_content_kwargs = kwargs
            if self.stall:
                await asyncio.sleep(0.05)

        async def wait_for_timeout(self, timeout):
            return None

        async def wait_for_function(self, expression, **kwargs):
            self.wait_for_function_kwargs = kwargs
            if self.wait_js_timeout:
                raise TimeoutError("wait js timeout")

        async def screenshot(self, **kwargs):
            self.screenshot_kwargs = kwargs

        async def close(self):
            self.closed = True

    class FakeBrowser:
        def __init__(self, page):
            self.page = page

        async def new_page(self, **kwargs):
            return self.page

    original_get_browser = renderer_mod._get_browser
    original_render_timeout = renderer_mod.RENDER_TIMEOUT_S
    try:
        page = FakePage()
        async def get_browser_ok():
            return FakeBrowser(page)
        renderer_mod._get_browser = get_browser_ok
        ok = await renderer_mod.render_png("<html></html>", "/tmp/unused.png", width=10, height=20, wait_ms=0)
        assert ok is True
        assert page.route_args == ("**/*", renderer_mod._route_request)
        assert page.set_content_kwargs["timeout"] == renderer_mod.NAVIGATION_TIMEOUT_MS
        assert page.screenshot_kwargs["timeout"] == renderer_mod.SCREENSHOT_TIMEOUT_MS
        assert page.closed is True

        wait_page = FakePage(wait_js_timeout=True)
        async def get_browser_wait_timeout():
            return FakeBrowser(wait_page)
        renderer_mod._get_browser = get_browser_wait_timeout
        wait_failed = await renderer_mod.render_png(
            "<html></html>", "/tmp/unused.png", width=10, height=20,
            wait_js="window.ready === true", wait_js_timeout_ms=1234,
        )
        assert wait_failed is False
        assert wait_page.wait_for_function_kwargs["timeout"] == 1234
        assert wait_page.screenshot_kwargs is None
        assert wait_page.closed is True

        stalled_page = FakePage(stall=True)
        async def get_browser_stalled():
            return FakeBrowser(stalled_page)
        renderer_mod._get_browser = get_browser_stalled
        renderer_mod.RENDER_TIMEOUT_S = 0.01
        timed_out = await renderer_mod.render_png("<html></html>", "/tmp/unused.png", width=10, height=20)
        assert timed_out is False
        assert stalled_page.closed is True
    finally:
        renderer_mod._get_browser = original_get_browser
        renderer_mod.RENDER_TIMEOUT_S = original_render_timeout
    print("[18] renderer 显式/整体超时 + 页面清理 OK")


def test_display_name_sanitizer() -> None:
    """昵称/群名保留普通标点与 ZWJ，仅移除控制/方向字符并限制长度。"""
    from wifepicker_core.utils import (
        build_user_map,
        resolve_member_name,
        sanitize_display_name,
    )

    ordinary_names = (
        "Tom & Jerry",
        "O'Brien",
        "小明@群主",
        "C# 爱好者",
        "AC/DC",
        "100% 甜",
        "👨‍👩‍👧 家庭",
        '<管理员 "A&B">',
    )
    for name in ordinary_names:
        assert sanitize_display_name(name) == name

    assert sanitize_display_name(" 天依✨ ") == "天依✨"
    assert sanitize_display_name("A\x00B\nC\u202eD<script>") == "ABCD<script>"
    assert sanitize_display_name("x" * 100) == "x" * 64
    assert sanitize_display_name("\x00\n\u202e", "安全兜底") == "安全兜底"

    members = [
        {"user_id": 1001, "card": "<管理员>\x00", "nickname": "备用"},
        {"user_id": 1002, "card": "", "nickname": "N" * 100},
        {"user_id": 1003, "card": "", "nickname": "👨‍👩‍👧 O'Brien & C#"},
    ]
    user_map = build_user_map(members)
    assert user_map["1001"] == "<管理员>"
    assert user_map["1002"] == "N" * 64
    assert user_map["1003"] == "👨‍👩‍👧 O'Brien & C#"
    assert resolve_member_name(members, "1001", "fallback") == "<管理员>"
    assert resolve_member_name([], "1004", "<>&") == "<>&"

    from wifepicker_core.core import upsert_user_wife_record

    records = []
    stored_name = "👨‍👩‍👧 O'Brien & C#"
    upsert_user_wife_record(
        records,
        user_id="2001",
        wife_id="1003",
        wife_name=stored_name,
        timestamp="2026-12-28T00:00:00",
        daily_limit=1,
    )
    assert records[0]["wife_name"] == stored_name
    print("[19] 显示名语义保留 + 控制字符清洗 + 存储语义 OK")


def test_display_name_truncation_preserves_clusters() -> None:
    from wifepicker_core.utils import sanitize_display_name

    clusters = {
        "family": "👨\u200d👩\u200d👧\u200d👦",
        "skin tone": "👍🏽",
        "combining accent": "e\u0301",
        "regional-indicator flag": "🇨🇳",
        "variation selector": "✈\ufe0f",
        "keycap": "1\ufe0f\u20e3",
        "emoji tag flag": "🏴\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
    }
    for name, cluster in clusters.items():
        for partial_len in range(1, len(cluster)):
            prefix = "x" * (64 - partial_len)
            assert sanitize_display_name(prefix + cluster) == prefix, (name, partial_len)

        exact_fit = "x" * (64 - len(cluster)) + cluster
        assert sanitize_display_name(exact_fit + "!") == exact_fit, name


def test_display_name_truncation_counts_flag_pairs() -> None:
    from wifepicker_core.utils import sanitize_display_name

    flags = "🇨🇳🇯🇵🇬🇧"
    prefix = "x" * 60
    assert sanitize_display_name(prefix + flags) == prefix + "🇨🇳🇯🇵"
    prefix = "x" * 61
    assert sanitize_display_name(prefix + flags) == prefix + "🇨🇳"


def test_display_name_truncation_preserves_fallback() -> None:
    from wifepicker_core.utils import sanitize_display_name

    oversized_cluster = "e" + "\u0301" * 64
    assert sanitize_display_name(oversized_cluster) == ""
    prefix = "x" * 63
    assert sanitize_display_name(oversized_cluster, prefix + "e\u0301") == prefix


def test_templates_escape_untrusted_html() -> None:
    """昵称/群名经 autoescape 后不能注入 HTML/JS，graph 仅内联 vis JS 可 safe。"""
    import jinja2

    plugin_dir = Path(__file__).resolve().parent.parent / "plugins" / "wifepicker"
    malicious = '</script><img src=x onerror="window.pwned=1">'
    env = jinja2.Environment(autoescape=True)

    ranking_template = (plugin_dir / "template" / "rbq_ranking.html").read_text(encoding="utf-8")
    ranking_html = env.from_string(ranking_template).render(
        group_id=GROUP,
        ranking=[{"uid": "1001", "name": malicious, "count": 1, "rank": 1}],
        title=malicious,
    )
    assert malicious not in ranking_html
    assert "&lt;/script&gt;" in ranking_html
    assert "onerror=&#34;window.pwned=1&#34;" in ranking_html

    graph_template = (plugin_dir / "template" / "graph_template.html").read_text(encoding="utf-8")
    trusted_vis_js = "window.visLoaded = true;"
    graph_html = env.from_string(graph_template).render(
        vis_js_content=trusted_vis_js,
        group_name=malicious,
        user_map={"1001": malicious},
        records=[{"user_id": "1001", "wife_id": "1002", "wife_name": malicious, "forced": False}],
        iterations=1,
    )
    assert trusted_vis_js in graph_html
    assert malicious not in graph_html
    assert "&lt;/script&gt;" in graph_html
    assert graph_template.count("| safe") == 1
    assert "vis_js_content | safe" in graph_template
    print("[20] 模板 autoescape + safe 边界 OK")


async def test_all() -> None:
    await test_load_and_store()
    await test_observe_records_active_and_passthrough()
    await test_draw_wife_daily_limit()
    await test_force_marry()
    await test_propose_flow()
    await test_propose_refuse_then_force()
    await test_admin_commands()
    await test_keyword_trigger()
    await test_graph_text_fallback()
    await test_propose_private_rejected()
    await test_graph_render_path()
    await test_concurrent_commands()
    await test_jrlp_command_alias()
    await test_global_triggers_declared()
    await test_keyword_trigger_chosen_bot_only()
    test_renderer_resource_url_allowlist()
    await test_renderer_redirects_fail_closed()
    await test_renderer_timeouts_and_page_cleanup()
    test_display_name_sanitizer()
    test_display_name_truncation_preserves_clusters()
    test_display_name_truncation_counts_flag_pairs()
    test_display_name_truncation_preserves_fallback()
    test_templates_escape_untrusted_html()
    print("\nALL WIFEPICKER TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(test_all())
