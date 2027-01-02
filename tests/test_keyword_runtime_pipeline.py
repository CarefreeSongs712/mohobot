"""#210 K1: offline regressions through the real message pipeline and lifecycle.

Only sockets, model responses and plugin hooks are fakes. Configuration, message
routing, command/ban interceptors, outbound scheduling and history remain real.
All files written by these tests belong to a TemporaryDirectory.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

# 插件测试可能把 sys.modules["main"] 重绑到插件自己的 main.py（例如
# tests/test_wifepicker.py），因此这里捕获应用模块对象，后续一律 patch 该对象，
# 而不是按模块名 "main" 查找。同 tests/test_application_song_retirement.py 的处理。
import main as application_main

MohobotApplication = application_main.MohobotApplication
from mohobot.ban.ban_filter import BanInterceptor
from mohobot.ban.store import BanStore
from mohobot.bot_manager import BotManager
from mohobot.context_manager import ContextManager
from mohobot.interceptors.command_handler import CommandHandler
from mohobot.interceptors.keyword_filter import KeywordFilter
from mohobot.message_handler import MessageHandler
from mohobot.models.config import BotConfig, GlobalConfig, ReplyConfig
from mohobot.models.onebot import Event
from mohobot.services.keyword_runtime import KeywordReplyRuntime
from mohobot.web_panel.app import WebPanel
from mohobot.ws_server import WSServer
from mohobot.utils.cq_code import extract_plain_text
from tests._group_control import PLUGIN_SRC


class _Socket:
    """A OneBot peer that acknowledges actual WSServer outbound payloads."""

    def __init__(self, ws, sent, message_ids):
        self.ws = ws
        self.sent = sent
        self.message_ids = message_ids
        self.instance = None
        self.closed = False

    async def send(self, payload):
        request = json.loads(payload)
        assert request["action"] in {
            "send_private_msg", "send_group_msg", "send_group_forward_msg",
        }, request
        message_id = next(self.message_ids)
        self.sent.append((self.instance.bot_id, request, message_id))
        # Feed the echo through the production response router as a real peer does.
        await self.ws._dispatch(self.instance, {
            "status": "ok", "retcode": 0, "echo": request["echo"],
            "data": {"message_id": message_id},
        })

    async def close(self):
        self.closed = True


class _Plugins:
    def __init__(self, trace):
        self.trace = trace
        self.replies = {}
        self.observed_reply = None
        self._plugins = []
        self.llm_excluded = set()
        self.disabled = set()

    def group_llm_excluded(self, group_id):
        return group_id in self.llm_excluded

    def group_disabled(self, group_id):
        return group_id in self.disabled

    async def collect_perception(self, bot_id, event, raw):
        self.trace.append(("perception", bot_id))
        return "offline perception"

    async def dispatch_observed(self, bot_id, event, raw, *, allow_no_prefix=True):
        self.trace.append(("observe", bot_id))
        return self.observed_reply is not None, self.observed_reply

    async def intercept(self, bot_id, event, raw):
        self.trace.append(("plugin", bot_id))
        text = extract_plain_text(event.message)
        return (True, self.replies[text]) if text in self.replies else (False, None)

    def list_plugins(self):
        return self._plugins


class _LLM:
    def __init__(self):
        self.calls = []

    async def chat_stream(self, **kwargs):
        self.calls.append(kwargs)
        yield "离线模型回复", True


class _Command(CommandHandler):
    async def intercept(self, bot_id, event, raw_event):
        self.trace.append(("command", bot_id))
        return await super().intercept(bot_id, event, raw_event)


class _Keyword(KeywordFilter):
    async def intercept(self, bot_id, event, raw_event):
        self.trace.append(("keyword", bot_id))
        return await super().intercept(bot_id, event, raw_event)


async def _drain_archives(ws):
    tasks = tuple(ws._archive_tasks)
    if tasks:
        await asyncio.gather(*tasks)


async def _dispatch_transport(ws, supervisor, instance, raw):
    """Drain the task created by _dispatch, without sleeps or polling."""
    before = set(supervisor._tasks)
    await ws._dispatch(instance, copy.deepcopy(raw))
    events = [task for task in supervisor._tasks - before
              if task.get_name().startswith("event:")]
    if events:
        await asyncio.gather(*events)
    await _drain_archives(ws)


class _Pipeline:
    def __init__(self, directory):
        self.root = Path(directory)
        self.trace = []
        self.sent = []
        self.message_ids = itertools.count(9000)
        self.inbound_ids = itertools.count(1)
        self.config = GlobalConfig(
            data_dir=directory, group_recent_msgs_count=0,
            reply=ReplyConfig(segment_reply=False, reply_quote=False),
        )
        self.manager = BotManager(directory)
        self.ws = WSServer(
            self.manager, data_dir=directory, global_config=self.config,
            outbound_interval=0,
        )
        self.instances = {}
        for bot_id, qq, reply in (("bot_001", 111, "第一只"), ("bot_002", 222, "第二只")):
            config = BotConfig(
                bot_id=bot_id, qq=qq, nickname=bot_id,
                keyword_replies={"hello": reply}, keyword_replies_enabled=True,
            )
            config.save(self.manager._bot_config_path(bot_id))
            sock = _Socket(self.ws, self.sent, self.message_ids)
            sock.instance = self.manager.register(qq, sock)
            self.instances[bot_id] = sock.instance
        self.contexts = ContextManager(directory)
        for method in ("capture_session", "load_context", "append_context"):
            setattr(self.contexts, method, AsyncMock(wraps=getattr(self.contexts, method)))
        self.llm = _LLM()
        self.database = SimpleNamespace(add_conversation=Mock())
        self.emotion = SimpleNamespace(
            build_context_block=AsyncMock(return_value=""), schedule_turn=Mock(),
        )
        self.plugins = _Plugins(self.trace)
        self.store = BanStore(directory)
        self.ban = BanInterceptor(store=self.store)
        self.command = _Command(self.contexts, self.llm, self.ws, self.plugins)
        self.command.trace = self.trace
        self.runtime = KeywordReplyRuntime(self.manager)
        self.keyword = _Keyword(config_provider=self.runtime.current_config)
        self.keyword.trace = self.trace
        self.handler = MessageHandler(
            self.ws, self.contexts, self.llm, self.plugins,
            data_dir=directory, global_config=self.config,
            reply_config=self.config.reply, database_manager=self.database,
            emotion_manager=self.emotion,
        )
        self.handler._sent_claims = self.ws._sent_claims
        self.handler.set_interceptors([self.ban, self.plugins, self.command, self.keyword])

    def publish(self, bot_id="bot_001", **changes):
        instance = self.manager.get(bot_id)
        instance.config = replace(instance.config, **changes)
        return instance.config

    def raw(self, message, *, bot_id="bot_001", private=True, user_id=7001,
            group_id=500, message_id=None, timestamp=None):
        mid = next(self.inbound_ids) if message_id is None else message_id
        raw = {
            "time": 1700000000 + mid if timestamp is None else timestamp,
            "self_id": self.instances[bot_id].qq, "post_type": "message",
            "message_type": "private" if private else "group",
            "message_id": mid, "user_id": user_id,
            "sender": {"user_id": user_id, "nickname": "离线用户"},
            "message": copy.deepcopy(message),
        }
        if not private:
            raw["group_id"] = group_id
        return raw

    async def dispatch(self, message, *, bot_id="bot_001", **kwargs):
        raw = self.raw(message, bot_id=bot_id, **kwargs)
        await self.handler.handle_event(bot_id, Event.from_dict(copy.deepcopy(raw)), raw)
        await _drain_archives(self.ws)
        return raw

    def history(self, *, private=True, bot_id="bot_001", chat_id=7001):
        relative = (f"history/{bot_id}/private/{chat_id}.jsonl" if private
                    else f"history/group/{chat_id}.jsonl")
        path = self.root / relative
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def assert_no_chat_work(self):
        assert self.llm.calls == []
        self.contexts.capture_session.assert_not_awaited()
        self.contexts.load_context.assert_not_awaited()
        self.contexts.append_context.assert_not_awaited()
        self.database.add_conversation.assert_not_called()
        self.emotion.build_context_block.assert_not_awaited()
        self.emotion.schedule_turn.assert_not_called()
        assert list((self.root / "contexts").rglob("*.json")) == []


@asynccontextmanager
async def _pipeline():
    with tempfile.TemporaryDirectory(prefix="keyword-pipeline-") as directory:
        pipeline = _Pipeline(directory)
        try:
            yield pipeline
        finally:
            await pipeline.ws.stop()
            await pipeline.handler.close()


def _at(qq, text):
    return [{"type": "at", "data": {"qq": str(qq)}},
            {"type": "text", "data": {"text": text}}]


async def test_keyword_hits_use_unified_send_and_history_without_chat_memory():
    async with _pipeline() as h:
        h.publish(keyword_replies={"heLLo": "首条", "hello world": "后条", "silent": ""})
        private = await h.dispatch("well HELLO WORLD")
        group = await h.dispatch(_at(111, "HELLO WORLD"), private=False)
        assert [(bot_id, request["action"], request["params"]["message"])
                for bot_id, request, _ in h.sent] == [
            ("bot_001", "send_private_msg", "首条"),
            ("bot_001", "send_group_msg", "首条"),
        ]
        assert all(request["echo"].startswith("send:") for _, request, _ in h.sent)
        assert h.manager._pending_responses == {} and h.manager._pending_sent == {}
        for raw, is_private, chat_id in ((private, True, 7001), (group, False, 500)):
            rows = h.history(private=is_private, chat_id=chat_id)
            assert [row["post_type"] for row in rows] == ["message", "message_sent"]
            assert rows[0]["message"] == raw["message"]
            sent = rows[1]
            assert sent["source"] == "auto" and sent["bot_id"] == "bot_001"
            assert extract_plain_text(sent["message"]) == "首条"
            assert h.instances["bot_001"].is_my_message(sent["message_type"], chat_id, sent["message_id"])
        assert not (h.root / "history/bot_001/group").exists()
        before = len(h.sent)
        await h.dispatch("silent")
        assert len(h.sent) == before, "空回复仍应消费，而不能掉入模型路径"
        assert h.history()[-1]["post_type"] == "message"
        h.assert_no_chat_work()


async def test_keyword_cannot_bypass_bans_auto_reply_group_gate_or_other_bot_mentions():
    async with _pipeline() as h:
        await h.store.upsert("ban-all", "7001")
        await h.dispatch("hello")
        assert h.trace == [] and h.sent == []
        assert h.history()[-1]["message"] == "hello"
        await h.dispatch("[自动回复] hello", user_id=7002)
        assert h.trace == [] and h.sent == []
        assert h.history(chat_id=7002)[-1]["message"] == "[自动回复] hello"
        # Both variants contain a matching rule, but fail different existing gates.
        await h.dispatch("hello", private=False, user_id=7002)
        await h.dispatch(_at(222, "/hello"), private=False, user_id=7002)
        assert not {"plugin", "command", "keyword"}.intersection(stage for stage, _ in h.trace)
        assert len(h.history(private=False, chat_id=500)) == 2
        assert h.sent == []
        await h.dispatch(_at(111, "hello"), private=False, user_id=7002)
        assert h.sent[-1][1]["params"]["message"] == "第一只"
        # Quoting a tracked bot reply is also an existing gate into keywords.
        quoted = [{"type": "reply", "data": {"id": str(h.sent[-1][2])}},
                  {"type": "text", "data": {"text": "hello"}}]
        await h.dispatch(quoted, private=False, user_id=7002)
        assert len(h.sent) == 2
        h.assert_no_chat_work()


async def test_plugins_builtin_commands_and_ab_keep_priority_over_keywords():
    async with _pipeline() as h:
        h.publish(keyword_replies={
            "plugin": "关键词不得覆盖插件", "/help": "关键词不得覆盖命令",
            "/ab": "关键词不得覆盖投票", "hello": "关键词兜底",
        })
        h.plugins.replies["plugin hello"] = "插件回复"
        await h.dispatch("plugin hello")
        assert [stage for stage, _ in h.trace] == ["perception", "observe", "plugin"]
        assert h.sent[-1][1]["params"]["message"] == "插件回复"
        h.trace.clear()
        # Unknown help category returns a real built-in response without rendering.
        await h.dispatch("/help offline-no-such-category")
        assert [stage for stage, _ in h.trace] == ["perception", "observe", "plugin", "command"]
        assert "未知分类" in h.sent[-1][1]["params"]["message"]
        h.trace.clear()
        await h.dispatch("hello")
        assert [stage for stage, _ in h.trace] == ["perception", "observe", "plugin", "command", "keyword"]
        assert h.sent[-1][1]["params"]["message"] == "关键词兜底"
        h.trace.clear()
        ab = SimpleNamespace(command=AsyncMock(return_value="投票已记录"))
        h.handler._persona_ab = ab
        await h.dispatch("/ab A", user_id=7002)
        assert h.trace == []
        ab.command.assert_awaited_once()
        assert ab.command.await_args.args[2] == ["A"]
        assert h.sent[-1][1]["params"]["message"] == "投票已记录"
        await h.store.upsert("ban-all", "7002")
        before = len(h.sent)
        await h.dispatch("/ab B", user_id=7002)
        ab.command.assert_awaited_once()
        assert len(h.sent) == before and h.trace == []
        h.assert_no_chat_work()


async def test_ping_and_group_exclusion_boundaries_remain_in_original_order():
    async with _pipeline() as h:
        h.plugins.llm_excluded = {500}
        h.publish(keyword_replies={"hello": "排除群关键词", "ping": "关键词PING"})
        await h.dispatch(_at(111, "hello"), private=False)
        await h.dispatch("ping", private=False)
        assert [request["params"]["message"] for _, request, _ in h.sent] == ["排除群关键词", "关键词PING"]
        h.publish(keyword_replies_enabled=False)
        await h.dispatch("/help offline-no-such-category", private=False)
        assert "未知分类" in h.sent[-1][1]["params"]["message"], "LLM 排除群仍允许内置命令"
        before_ping = len(h.sent)
        await h.dispatch("ping", private=False)
        await h.dispatch(_at(111, "hello"), private=False)
        assert len(h.sent) == before_ping, "LLM 排除群仍静默拦截 PONG 和聊天"
        h.plugins.llm_excluded = set()
        await h.dispatch("ping", private=False)
        assert h.sent[-1][1]["params"]["message"] == "PONG"
        h.publish(keyword_replies_enabled=True)
        h.config.external_service_groups = [500]
        h.trace.clear()
        before = len(h.sent)
        await h.dispatch(_at(111, "hello"), private=False)
        await h.dispatch("/help offline-no-such-category", private=False)
        assert h.trace == [] and len(h.sent) == before
        assert h.history(private=False, chat_id=500)[-1]["message"] == "/help offline-no-such-category"
        # A keyword hit already selected by the interceptor must still obey the
        # transport guard if the group becomes external before the socket send.
        h.config.external_service_groups = []
        real_send = h.ws.send_message_with_status

        async def becomes_external(*args, **kwargs):
            h.config.external_service_groups = [500]
            return await real_send(*args, **kwargs)

        with patch.object(h.ws, "send_message_with_status", side_effect=becomes_external) as send:
            await h.dispatch(_at(111, "hello"), private=False)
        send.assert_awaited_once()
        assert len(h.sent) == before
        assert h.history(private=False, chat_id=500)[-1]["post_type"] == "message"
        await h.dispatch("hello")  # Private messages ignore external group gates.
        assert h.sent[-1][1]["params"]["message"] == "排除群关键词"
        h.assert_no_chat_work()


async def test_two_bots_use_independent_rules_and_keep_global_command_dedup():
    async with _pipeline() as h:
        await asyncio.gather(h.dispatch("hello"), h.dispatch("hello", bot_id="bot_002"))
        assert {(bot_id, request["params"]["message"]) for bot_id, request, _ in h.sent} == {
            ("bot_001", "第一只"), ("bot_002", "第二只"),
        }
        # A plugin-declared global command can fall through to keywords. The
        # existing cross-account claim must still run before either matcher.
        class GlobalTrigger:
            global_triggers = {"/keyword-global"}

        h.plugins._plugins = [{"name": "offline", "instance": GlobalTrigger(),
                               "info": {"commands": ["keyword-global"]}}]
        for bot_id in h.instances:
            h.publish(bot_id, keyword_replies={"/keyword-global": bot_id})
            h.manager.note_group_message(bot_id, 500)
        h.sent.clear()
        h.trace.clear()
        await asyncio.gather(*(
            h.dispatch("/keyword-global", bot_id=bot_id, private=False,
                       message_id=100 + index, timestamp=1800000000)
            for index, bot_id in enumerate(h.instances)
        ))
        assert len(h.sent) == 1
        winner = h.sent[0][0]
        assert h.sent[0][1]["params"]["message"] == winner
        assert [bot for stage, bot in h.trace if stage == "keyword"] == [winner]
        rows = h.history(private=False, chat_id=500)
        assert [row["post_type"] for row in rows] == ["message", "message_sent"]
        assert not (h.root / "history/bot_001/group").exists()
        h.assert_no_chat_work()


async def test_disabled_or_malformed_rules_skip_whole_keyword_set_and_legacy_mode_survives():
    async with _pipeline() as h:
        raw = h.raw("hello")
        event = Event.from_dict(raw)
        # No partial match of the valid first row in a malformed imported set.
        for malformed in ({"hello": "bad", " ": "catch-all"},
                          {"hello": "bad", "HELLO": "duplicate"},
                          {"hello": "bad", "other": 3}):
            h.publish(keyword_replies=malformed)
            assert await h.keyword.intercept("bot_001", event, raw) == (False, None)
        for changes in ({"keyword_replies_enabled": False}, {"keyword_replies_enabled": "true"},
                        {"enabled": 1}, {"enabled": False}):
            h.publish(enabled=True, keyword_replies_enabled=True, keyword_replies={"hello": "bad"})
            h.publish(**changes)
            assert await h.keyword.intercept("bot_001", event, raw) == (False, None)
        h.publish(enabled=True, keyword_replies_enabled=True, keyword_replies={"hello": "当前规则"})
        instance = h.manager.get("bot_001")
        current = instance.config
        for field in ("bound", "stale"):
            original = getattr(instance, field)
            setattr(instance, field, not original)
            try:
                assert h.runtime.current_config("bot_001") is None
                assert await h.keyword.intercept("bot_001", event, raw) == (False, None)
            finally:
                setattr(instance, field, original)
        instance.config = replace(current, bot_id="bot_002")
        assert h.runtime.current_config("bot_001") is None
        assert await h.keyword.intercept("bot_001", event, raw) == (False, None)
        instance.config = current
        assert h.runtime.current_config("bot_001") is current
        assert await h.keyword.intercept("bot_missing", event, raw) == (False, None)
        h.publish(enabled=True, keyword_replies_enabled=False, keyword_replies={"hello": "保留"})
        await h.dispatch("hello")
        assert len(h.llm.calls) == 1, "关闭时必须继续原 LLM 链，不能静默消费"
        assert h.sent[-1][1]["params"]["message"] == "离线模型回复"
        h.contexts.append_context.assert_awaited_once()
        entries = await h.contexts.load_context("bot_001", "private", "7001")
        assert [entry["content"] for entry in entries] == ["hello", "离线模型回复"]
        assert h.manager.get("bot_001").config.keyword_replies == {"hello": "保留"}
        legacy = KeywordFilter({"HELLO": "legacy"})
        assert await legacy.intercept("unknown-bot", event, raw) == (True, "legacy")
        legacy.update_keywords({"hello": ""})
        assert await legacy.intercept("unknown-bot", event, raw) == (True, "")


async def test_main_shares_runtime_with_panel_and_reloads_event_api_configuration():
    with tempfile.TemporaryDirectory(prefix="keyword-wiring-") as directory:
        root = Path(directory)
        config = GlobalConfig(data_dir=str(root / "data"), plugins_dir=str(root / "plugins"))
        shutil.copytree(PLUGIN_SRC, root / "plugins" / "group_control")
        config.log_dir = str(root / "logs")
        config.interceptor.keyword_file = str(root / "unused-keywords.json")
        config.database.enabled = False
        config.music_knowledge = {"enabled": False}
        config.anysearch.enabled = False
        config.emotion.enabled = False
        config.knowledge.enabled = False
        config.news.enabled = False
        config.tts.enabled = False
        config.context_summary_sweep_enabled = False
        config.server.outbound_interval = 0
        config.reply = ReplyConfig(segment_reply=False, reply_quote=False)
        config.web_panel.enabled = True
        config.web_panel.password_hash = WebPanel._hash_password("offline-keyword-only")
        path = root / "global.yaml"
        config.save(path)
        seed = BotManager(config.data_dir)
        cfg = seed.create_bot("离线 Bot", qq=111)
        cfg.keyword_replies = {"hello": "存量规则"}
        cfg.save(seed._bot_config_path(cfg.bot_id))
        app = MohobotApplication(str(path))
        sent = []
        message_ids = itertools.count(19000)
        # Real startup, only listening/model boundaries are stubbed. Constructor
        # spies record the exact capability handed to both production consumers.
        # Patch the captured application module: another test in the same worker
        # may have rebound sys.modules["main"] to a plugin's main.py.
        with patch.object(application_main, "KeywordReplyRuntime", wraps=KeywordReplyRuntime) as runtime_factory, \
                patch.object(application_main, "KeywordFilter", wraps=KeywordFilter) as filter_factory, \
                patch.object(application_main, "WebPanel", wraps=WebPanel) as panel_factory, \
                patch.object(WebPanel, "_install_log_sink"), \
                patch.object(MohobotApplication, "_run_web_panel", new=AsyncMock()), \
                patch.object(MohobotApplication, "_maybe_start_review_panel"), \
                patch("mohobot.llm_service.LLMService._provider_identities", return_value={"chat": None, "vision": None, "emotion": None}), \
                patch.object(WSServer, "start", new=AsyncMock()) as ws_start:
            try:
                await app.startup()
                ws_start.assert_awaited_once()
                runtime_factory.assert_called_once_with(app._bot_manager)
                provider = filter_factory.call_args.kwargs["config_provider"]
                runtime = panel_factory.call_args.kwargs["keyword_runtime"]
                assert provider.__self__ is runtime
                assert provider.__func__ is KeywordReplyRuntime.current_config
                chain = app._message_handler._interceptors
                assert [type(item) for item in chain] == [
                    BanInterceptor, type(app._plugin_system), CommandHandler, KeywordFilter,
                ]
                llm = Mock(wraps=app._llm_service.chat_stream)
                with patch.object(app._llm_service, "chat_stream", llm), \
                        patch.object(app._context_manager, "append_context", new=AsyncMock()) as append:
                    ws = app._ws_server
                    manager = app._bot_manager

                    def connect(role):
                        sock = _Socket(ws, sent, message_ids)
                        sock.instance = manager.register(111, sock, client_role=role)
                        return sock.instance

                    event_peer = connect("Event")
                    api_peer = connect("API")
                    assert event_peer.config is api_peer.config
                    assert runtime.current_config(cfg.bot_id) is event_peer.config
                    assert not event_peer.config.keyword_replies_enabled
                    assert runtime.current_config("bot_missing") is None
                    raw = {
                        "time": 1700000000, "self_id": 111, "post_type": "message",
                        "message_type": "private", "message_id": 100, "user_id": 7001,
                        "sender": {"user_id": 7001, "nickname": "离线用户"}, "message": "hello",
                    }
                    panel = app._web_panel
                    panel._tokens["offline"] = time.time() + 60
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=panel._app), base_url="http://offline",
                        headers={"Authorization": "Bearer offline"},
                    ) as client:
                        url = f"/api/bots/{cfg.bot_id}/config"

                        async def save(*, enabled, reply=None):
                            response = await client.get(url)
                            assert response.status_code == 200, response.text
                            view = response.json()
                            assert view["keyword_reply_runtime"]["supported"] is True
                            body = {"data": {}, "keyword_reply_activation": {
                                "version": 1, "enabled": enabled,
                                "baseline": view["keyword_reply_runtime"]["baseline"],
                            }}
                            if reply is not None:
                                body.update(keyword_reply_entries=[{"keyword": "hello", "reply": reply}],
                                            keyword_reply_baseline=view["keyword_reply_editor"]["baseline"])
                            response = await client.put(url, json=body)
                            assert response.status_code == 200, response.text
                            return (await client.get(url)).json()

                        active = await save(enabled=True)
                        assert active["keyword_reply_runtime"]["status"] == "active"
                        published = event_peer.config
                        assert api_peer.config is published is runtime.current_config(cfg.bot_id)
                        await _dispatch_transport(ws, app._task_supervisor, event_peer, raw)
                        assert sent[-1][1]["params"]["message"] == "存量规则"
                        await save(enabled=True, reply="热更规则")
                        assert event_peer.config is api_peer.config and event_peer.config is not published
                        raw.update(message_id=101, time=1700000001)
                        await _dispatch_transport(ws, app._task_supervisor, event_peer, raw)
                        assert sent[-1][1]["params"]["message"] == "热更规则"
                        before = len(sent)
                        await save(enabled=False)
                        # An excluded group makes fallthrough observable without a model call.
                        excluded = await app._plugin_system.commit_plugin_config(
                            "group_control", {"llm_excluded_groups": [500]},
                        )
                        assert excluded is not None and excluded["application"] == "applied"
                        group = dict(raw, message_type="group", group_id=500, message_id=102,
                                     message=_at(111, "hello"))
                        await _dispatch_transport(ws, app._task_supervisor, event_peer, group)
                        assert len(sent) == before
                        assert event_peer.config.keyword_replies == {"hello": "热更规则"}
                        await save(enabled=True)
                        # Same-role reconnect invalidates the previous event peer.
                        old = event_peer
                        event_peer = connect("Event")
                        assert old.stale and event_peer.config is api_peer.config
                        await _dispatch_transport(ws, app._task_supervisor, old, group)
                        assert len(sent) == before
                        group["message_id"] = 103
                        await _dispatch_transport(ws, app._task_supervisor, event_peer, group)
                        assert len(sent) == before + 1
                        manager.unregister(old)
                        assert runtime.current_config(cfg.bot_id) is event_peer.config
                        # Fully disconnect and register again: the config must come from disk.
                        disconnected_config = event_peer.config
                        manager.unregister(event_peer)
                        manager.unregister(api_peer)
                        assert runtime.current_config(cfg.bot_id) is None
                        replacement = connect("Universal")
                        assert replacement.config is not disconnected_config
                        assert replacement.config.keyword_replies_enabled is True
                        assert replacement.config.keyword_replies == {"hello": "热更规则"}
                        group["message_id"] = 104
                        await _dispatch_transport(ws, app._task_supervisor, replacement, group)
                        assert len(sent) == before + 2
                        assert sent[-1][1]["params"]["message"] == "热更规则"
                        assert runtime.current_config(cfg.bot_id) is replacement.config
                        llm.assert_not_called()
                        append.assert_not_awaited()
                        assert list((Path(config.data_dir) / "contexts").rglob("*.json")) == []
            finally:
                await app.shutdown()


async def main():
    for name, target in sorted(globals().items()):
        if name.startswith("test_"):
            await target()
            print(f"PASS {name}")


if __name__ == "__main__":
    asyncio.run(main())
