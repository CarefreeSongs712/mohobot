# group_control 插件：配置 schema、热更新、完全禁用群与出站拦截回归。

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests._group_control import load_group_control


async def test_plugin_schema_defaults_config_and_hot_policy(tmp_path: Path) -> None:
    system = await load_group_control(tmp_path)
    try:
        meta = next(m for m in system._plugins if m["name"] == "group_control")
        assert meta["loaded"] and meta["error"] is None
        schema = system.get_config_schema("group_control")
        assert schema["llm_excluded_groups"]["type"] == "list"
        assert schema["llm_excluded_groups"]["default"] == []
        assert schema["disabled_groups"]["type"] == "list"
        assert schema["disabled_groups"]["default"] == []
        assert system.get_plugin_config("group_control") == {
            "llm_excluded_groups": [], "disabled_groups": [],
        }
        assert not system.group_llm_excluded(100)
        assert not system.group_disabled(300)

        result = await system.commit_plugin_config("group_control", {
            "llm_excluded_groups": "100, 200,bad,0,-5,200",
            "disabled_groups": ["300", " 301 ", "oops", "-1"],
        })
        assert result is not None and result["application"] == "applied"
        assert result["config"]["llm_excluded_groups"] == ["100", "200", "bad", "0", "-5", "200"]
        assert result["config"]["disabled_groups"] == ["300", " 301 ", "oops", "-1"]
        archive = tmp_path / "data" / "plugins_config" / "group_control.json"
        saved = json.loads(archive.read_text(encoding="utf-8"))
        assert saved["disabled_groups"] == ["300", " 301 ", "oops", "-1"]

        for gid in (100, "200", 200):
            assert system.group_llm_excluded(gid) is True
        for bad in (0, -5, 300, "bad", None, True, 200.9):
            assert system.group_llm_excluded(bad) is False
        for gid in (300, "301"):
            assert system.group_disabled(gid) is True
        for bad in (100, 0, -1, "oops", None, False):
            assert system.group_disabled(bad) is False

        # 配置保存立即热生效，无需重载插件。
        result = await system.commit_plugin_config("group_control", {
            "llm_excluded_groups": [500],
            "disabled_groups": "600,700",
        })
        assert result is not None and result["application"] == "applied"
        assert system.group_llm_excluded(100) is False
        assert system.group_llm_excluded(500) is True
        assert system.group_disabled(300) is False
        assert system.group_disabled(600) is True
        assert system.group_disabled("700") is True

        # 禁用插件后策略失效；重新启用后按保存的配置恢复。
        assert await system.set_enabled("group_control", False)
        assert system.group_llm_excluded(500) is False
        assert system.group_disabled(600) is False
        assert await system.set_enabled("group_control", True)
        assert system.group_llm_excluded(500) is True
        assert system.group_disabled(600) is True
    finally:
        await system.shutdown_plugins()


async def test_plugin_policy_hooks_must_be_sync(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugins" / "bad_policy"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "main.py").write_text(
        "class Plugin:\n"
        "    async def group_disabled(self, group_id):\n"
        "        return True\n"
        "    async def on_startup(self):\n"
        "        pass\n",
        encoding="utf-8",
    )
    from mohobot.interceptors.plugin_system import PluginSystem

    system = PluginSystem(plugins_dir=str(tmp_path / "plugins"), data_dir=str(tmp_path / "data"))
    try:
        assert await system.load_plugins() == 0
        meta = next(m for m in system._plugins if m["name"] == "bad_policy")
        assert meta["error"] and "group_disabled 必须是同步函数" in meta["error"]
        assert system.group_disabled(123) is False
    finally:
        await system.shutdown_plugins()


async def test_plugin_disabled_group_gates_all_events_after_archive(tmp_path: Path) -> None:
    from mohobot.message_handler import MessageHandler
    from mohobot.models.onebot import Event

    system = await load_group_control(tmp_path, llm="2002", disabled="3003,4004")
    trace: list[str] = []

    class Handler(MessageHandler):
        async def _archive_event(self, bot_id, event, raw):
            trace.append("archive")
            await super()._archive_event(bot_id, event, raw)

        async def _handle_message(self, bot_id, event, raw):
            trace.append("message")

        async def _handle_notice(self, bot_id, event, raw):
            trace.append("notice")

        async def _handle_request(self, bot_id, event, raw):
            trace.append("request")

    handler = Handler(
        ws_server=None, context_manager=None, llm_service=None,
        plugin_system=system, data_dir=str(tmp_path), global_config=None,
    )
    try:
        message = {
            "time": 1, "self_id": 11, "post_type": "message",
            "message_type": "group", "group_id": 3003, "user_id": 22,
            "sender": {"user_id": 22}, "message_id": 7, "message": "ignored",
        }
        await handler.handle_event("bot_001", Event.from_dict(message), message)
        notice = {
            "time": 1, "self_id": 11, "post_type": "notice",
            "notice_type": "group_upload", "group_id": 3003,
        }
        await handler.handle_event("bot_001", Event.from_dict(notice), notice)
        request = {
            "time": 1, "self_id": 11, "post_type": "request",
            "request_type": "group", "group_id": 3003,
            "user_id": 22, "sender": {"user_id": 22},
        }
        await handler.handle_event("bot_001", Event.from_dict(request), request)
        outside = dict(message, group_id=700, message_id=9)
        await handler.handle_event("bot_001", Event.from_dict(outside), outside)
        llm_only = dict(message, group_id=2002, message_id=10)
        await handler.handle_event("bot_001", Event.from_dict(llm_only), llm_only)
        private = {
            "time": 1, "self_id": 11, "post_type": "message",
            "message_type": "private", "group_id": 3003, "user_id": 22,
            "sender": {"user_id": 22}, "message_id": 8, "message": "private is not gated",
        }
        await handler.handle_event("bot_001", Event.from_dict(private), private)

        assert trace == [
            "archive", "archive", "message", "archive", "message",
            "archive", "message",
        ], trace
        archive = tmp_path / "history" / "group" / "3003.jsonl"
        assert archive.exists()
        assert json.loads(archive.read_text(encoding="utf-8"))["message_id"] == 7
    finally:
        await handler.close()
        await system.shutdown_plugins()


class _Sock:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, payload: str) -> None:
        self.sent.append(payload)


async def _ws_with_policy(tmp_path: Path, *, llm="", disabled="", external=()):
    from mohobot.bot_manager import BotInstance, BotManager
    from mohobot.models.config import BotConfig, GlobalConfig
    from mohobot.ws_server import WSServer

    system = await load_group_control(tmp_path, llm=llm, disabled=disabled)
    manager = BotManager(data_dir=str(tmp_path))
    sock = _Sock()
    manager._bots["bot_001"] = BotInstance(
        "bot_001", sock, BotConfig(bot_id="bot_001", qq=11), bound=True,
    )
    cfg = GlobalConfig(external_service_groups=list(external))
    ws = WSServer(
        bot_manager=manager, global_config=cfg, data_dir=str(tmp_path),
        plugin_system=system,
    )
    return system, ws, sock, cfg


async def test_disabled_group_blocks_outbound_all_actions_and_allows_rest(tmp_path: Path) -> None:
    system, ws, sock, _cfg = await _ws_with_policy(tmp_path, disabled="3003")
    try:
        for action, params in (
            ("send_group_msg", {"group_id": 3003, "message": "blocked"}),
            ("send_group_forward_msg", {"group_id": 3003, "messages": []}),
            ("send_msg", {"message_type": "group", "group_id": 3003, "message": "blocked"}),
            ("send_group_msg_async", {"group_id": "3003", "message": "blocked"}),
        ):
            await ws.send_to_bot("bot_001", action, params)
        await asyncio.sleep(0.05)
        assert sock.sent == []

        await ws.send_to_bot("bot_001", "send_group_msg", {"group_id": 700, "message": "allowed"})
        await ws.send_to_bot("bot_001", "send_private_msg", {"user_id": 3003, "message": "private allowed"})
        assert len(sock.sent) == 2
        assert json.loads(sock.sent[0])["params"]["group_id"] == 700
        assert json.loads(sock.sent[1])["params"]["user_id"] == 3003
    finally:
        await ws.stop()
        await system.shutdown_plugins()


async def test_queued_send_rechecks_plugin_policy_and_reports_reason(tmp_path: Path) -> None:
    system, ws, sock, _cfg = await _ws_with_policy(tmp_path)
    try:
        await ws.send_group_msg("bot_001", 700, "prime")
        pending = asyncio.create_task(ws.send_group_msg("bot_001", 482999198, "queued"))
        await asyncio.sleep(0.02)
        result = await system.commit_plugin_config(
            "group_control", {"disabled_groups": ["482999198"]},
        )
        assert result is not None and result["application"] == "applied"
        outcome: dict = {}
        await ws._send_tracked_impl(
            "bot_001", "send_group_msg",
            {"group_id": 482999198, "message": "blocked outcome"},
            "group", 482999198, outcome=outcome,
        )
        assert outcome == {"status": "blocked", "reason": "group_disabled"}
        await pending
        await asyncio.sleep(0.05)
        assert len(sock.sent) == 1
        assert json.loads(sock.sent[0])["params"]["group_id"] == 700
    finally:
        await ws.stop()
        await system.shutdown_plugins()


def test_group_control_is_not_a_builtin_system_plugin() -> None:
    root = Path(__file__).resolve().parent.parent
    assert not (root / "plugins" / "group_control").exists()
    assert (root / "tests" / "fixtures" / "group_control" / "main.py").is_file()
    assert "group_control" not in {p.stem for p in (root / "plugins").glob("*.py")}
