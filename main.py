#!/usr/bin/env python3
"""Mohobot — Multi-Bot AI Framework (OneBot v11 Reverse WebSocket).

Entry point: initializes all services and starts the WebSocket server + web panel.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any

from loguru import logger

from mohobot import __version__
from mohobot.bot_manager import BotManager
from mohobot.context_manager import ContextManager
from mohobot.db.database_manager import DatabaseManager
from mohobot.file_store import ensure_dir
from mohobot.image_cache import ImageCache
from mohobot.interceptors.command_handler import CommandHandler
from mohobot.interceptors.keyword_filter import KeywordFilter
from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.llm_service import LLMService
from mohobot.services.usage import UsageRecorder
from mohobot.message_handler import MessageHandler
from mohobot.models.config import GlobalConfig
from mohobot.persona_service import PersonaService
from mohobot.plugin_market import MarketService
from mohobot.plugin_market.journal import MarketJournal
from mohobot.services.keyword_runtime import KeywordReplyRuntime
from mohobot.services.task_supervisor import TaskSupervisor
from mohobot.utils.logger import setup_logger
from mohobot.web_panel.app import WebPanel
from mohobot.ws_server import WSServer


class MohobotApplication:
    """Main application container — wires all components together."""

    def __init__(self, config_path: str = "./config/global.yaml"):
        self._config_path = config_path
        self._config: GlobalConfig | None = None
        self._bot_manager: BotManager | None = None
        self._ws_server: WSServer | None = None
        self._context_manager: ContextManager | None = None
        self._persona_service: PersonaService | None = None
        self._llm_service: LLMService | None = None
        self._image_cache: ImageCache | None = None
        self._message_handler: MessageHandler | None = None
        self._plugin_system: PluginSystem | None = None
        self._plugin_market: MarketService | None = None
        self._web_panel: WebPanel | None = None
        self._database_manager: DatabaseManager | None = None
        self._usage_recorder: UsageRecorder | None = None
        self._song_matcher: Any | None = None
        self._retiring_song_matcher: Any | None = None
        self._song_info_service: Any | None = None
        self._tts_service: Any | None = None
        self._emotion_manager: Any | None = None
        self._knowledge_service: Any | None = None
        self._news_service: Any | None = None
        self._news_collector: Any | None = None
        self._offline_watchdog: Any | None = None
        # 历史归档维护屏障(issue #8): Web 面板热清理/恢复 history 时冻结写入
        from mohobot.services.history_barrier import HistoryBarrier
        self._history_barrier = HistoryBarrier()
        self._task_supervisor = TaskSupervisor()
        self._running = False
        self._shutting_down = False
        self._shutdown_retry_required = False
        self._shutdown_completed: dict[str, Any] = {}

    async def startup(self) -> None:
        """Initialize all components and start servers."""
        if self._shutdown_retry_required:
            raise RuntimeError("previous shutdown is incomplete; retry shutdown before startup")
        self._shutdown_completed.clear()
        if self._task_supervisor.stopping:
            self._task_supervisor = TaskSupervisor()
        logger.info(f"Mohobot v{__version__} starting up...")

        # 1. Load config
        self._config = GlobalConfig.load(self._config_path)
        data_dir_abs = Path(self._config.data_dir).resolve()
        # Recover before discovery, service startup, or binding a listening socket.
        await MarketJournal(data_dir_abs, data_dir_abs / "plugins").recover()

        # 2. Ensure data directories exist
        await ensure_dir(self._config.data_dir)
        await ensure_dir(f"{self._config.data_dir}/bots")
        await ensure_dir(f"{self._config.data_dir}/history")
        await ensure_dir(f"{self._config.data_dir}/contexts")
        await ensure_dir(f"{self._config.data_dir}/cache/images")
        await ensure_dir(self._config.plugins_dir)

        # 3. Initialize core services
        self._bot_manager = BotManager(data_dir=self._config.data_dir)
        # 旧格式迁移: data/bots/{qq} (无 bot_id) → 自动编号 bot_id 目录
        self._bot_manager.migrate_legacy_bots()
        self._context_manager = ContextManager(data_dir=self._config.data_dir)
        self._persona_service = PersonaService(
            self._config.data_dir, self._bot_manager, self._context_manager,
        )
        await self._persona_service.startup()
        self._usage_recorder = UsageRecorder(self._config.data_dir)

        # 全局歌曲知识库(识别 + LLM 前注入)。
        # music_knowledge 未启用/初始化失败 → 降级(正常聊天不受影响)。
        # 索引缓存/后台构建: 缓存命中时数秒内就绪; miss 时先启动服务,
        # 索引在后台构建(期间歌曲识别为空, 不影响聊天)。
        # 面板内重启: 上一实例的构建线程可能仍在退出。先继续排空, 尚未退出时
        # 不创建第二个 matcher, 避免新旧构建线程并发写同一 cache 目录(#164 审查 P3)。
        drained = self._drain_song_matcher()
        if not drained:
            logger.error(
                "上一轮歌曲索引构建线程未在 5.0s 内退出, "
                "跳过创建新实例以免并发构建"
            )
        music_cfg = (self._config.music_knowledge or {})
        if drained and music_cfg.get("enabled", True):
            try:
                from mohobot.music_knowledge import SongInfoMatcher, SongInfoService
                from mohobot.music_knowledge.location import resolve_song_database
                song_db_cfg = resolve_song_database(music_cfg, self._config.data_dir)
                music_cfg = {**music_cfg, "song_database": song_db_cfg}
                db_folder, db_file = song_db_cfg["db_folder"], song_db_cfg["db_file"]

                index_cache_cfg = music_cfg.get("index_cache")
                if not isinstance(index_cache_cfg, dict):
                    index_cache_cfg = {}
                index_cache_cfg = dict(index_cache_cfg)
                index_cache_cfg.setdefault("enabled", True)
                index_cache_cfg.setdefault("keep", 2)
                if not index_cache_cfg.get("dir"):
                    # 默认落在 data/cache 下(备份默认跳过 cache/song_index)。
                    index_cache_cfg["dir"] = os.path.join(
                        self._config.data_dir, "cache", "song_index",
                    )
                build_cfg = music_cfg.get("build")
                if not isinstance(build_cfg, dict):
                    build_cfg = {}
                build_cfg = dict(build_cfg)
                build_cfg.setdefault("mode", "thread")
                build_cfg.setdefault("yield_every", 500)

                self._song_matcher = SongInfoMatcher(
                    db_folder=db_folder, db_file=db_file,
                    fuzzy=bool(music_cfg.get("fuzzy_enabled", True)),
                    min_confidence=float(music_cfg.get("min_confidence", 0.8) or 0.8),
                    index_cache=index_cache_cfg,
                    build=build_cfg,
                )
                self._song_info_service: SongInfoService | None = SongInfoService(music_cfg)
                source = self._song_matcher.index_source
                count = self._song_matcher.song_count()
                if source == "cache":
                    logger.info(
                        f"全局歌曲知识库已加载(SongInfoMatcher + SongInfoService): "
                        f"索引缓存命中, {count} 首"
                    )
                elif self._song_matcher.is_ready():
                    if count:
                        logger.info(
                            f"全局歌曲知识库已加载(SongInfoMatcher + SongInfoService): "
                            f"索引已构建, {count} 首"
                        )
                    else:
                        logger.warning(
                            "歌曲知识库为空, 歌曲识别将在 VCPedia 同步完成前不可用"
                        )
                else:
                    logger.info(
                        "全局歌曲知识库已加载(SongInfoMatcher + SongInfoService): "
                        "索引缓存未命中/已失效, 后台构建中(构建完成前歌曲识别降级为空)"
                    )
            except Exception as e:
                self._drain_song_matcher()
                logger.warning(f"全局歌曲知识库初始化失败, 已降级: {e}")

        self._image_cache = ImageCache(cache_dir=f"{self._config.data_dir}/cache")
        self._llm_service = LLMService(
            global_config=self._config,
            image_cache=self._image_cache,
            usage_recorder=self._usage_recorder,
            song_annotator=self._make_song_annotator(),
            persona_service=self._persona_service,
        )
        from mohobot.services.persona_ab import PersonaABService
        self._persona_ab_service = PersonaABService(
            self._config.data_dir, self._config.persona_ab, self._persona_service, self._llm_service,
        )
        await self._persona_ab_service.startup()
        # 上下文 AI 总结压缩: 注入总结回调 + trim/时间压缩配置(WebUI 保存后可热同步)
        self._context_manager.set_summarizer(self._llm_service.summarize_context)
        self._context_manager.set_trim_config(
            enabled=self._config.context_summary_enabled,
            at_rounds=self._config.context_trim_at_rounds,
            remove_rounds=self._config.context_trim_remove_rounds,
            age_hours=self._config.context_summary_age_hours,
            sweep_enabled=self._config.context_summary_sweep_enabled,
            sweep_interval_minutes=self._config.context_summary_sweep_interval_minutes,
            min_interval_hours=self._config.context_summary_min_interval_hours,
        )
        # 全局情感系统(好感度/亲密度/关系阶段/长期记忆; 移植自 emotionai_pro)。
        # emotion.enabled 开关在启动时读取, 修改后重启生效; 失败降级(正常聊天不受影响)。
        self._emotion_manager = None
        if self._config.emotion.enabled:
            try:
                from mohobot.emotion import EmotionManager
                self._emotion_manager = EmotionManager(
                    data_dir=self._config.data_dir,
                    config=self._config.emotion,
                    llm_service=self._llm_service,
                    task_supervisor=self._task_supervisor,
                    admins=list(self._config.admins),
                    bot_name_provider=self._emotion_bot_name,
                )
                await self._emotion_manager.startup()
                logger.info("全局情感系统已加载(EmotionManager)")
            except Exception as e:
                self._emotion_manager = None
                logger.warning(f"情感系统初始化失败, 已降级: {e}")

        # TTS 语音合成(可切换后端: 自建 HTTP 服务 / MiniMax 云端)。
        # tts.enabled 未开启/初始化失败 → 降级为 None(正常聊天不受影响)。
        self._tts_service = None
        if self._config.tts.enabled and self._config.tts.base_url:
            try:
                from mohobot.services.tts import TTSService
                self._tts_service = TTSService(
                    self._config.tts,
                    task_supervisor=self._task_supervisor,
                    usage_recorder=self._usage_recorder,
                )
                if not self._config.tts.api_key:
                    logger.warning("TTS 已启用但未配置 api_key(MOHOBOT_TTS_API_KEY 或 tts.api_key), 合成将失败")
                if self._config.tts.backend == "minimax" and not self._config.tts.voice_id:
                    logger.warning("TTS(minimax 后端)已启用但未配置全局 voice_id(tts.voice_id)")
                logger.info(
                    f"TTS 服务已创建: backend={self._config.tts.backend} {self._config.tts.base_url}"
                )
            except Exception as e:
                self._tts_service = None
                logger.warning(f"TTS 服务初始化失败, 已降级: {e}")

        # 知识库(虚拟歌手 RAG): embedding 语义检索 + 可选 rerank, LLM 工具接入。
        # enabled 开关启动时读取; 初始化失败 → 降级并摘除工具(正常聊天不受影响)。
        # 注意: 依赖缺失(numpy/openai)时 import 也会失败, 必须整体落在降级范围内。
        self._knowledge_service = None
        if self._config.knowledge.enabled:
            try:
                from mohobot.knowledge import KnowledgeService
                from mohobot.knowledge.tools import (
                    register_knowledge_tools, unregister_knowledge_tools,
                )
                chat_fallback_key = (
                    self._config.llm.chat_api_key
                    or os.environ.get("MOHOBOT_LLM_API_KEY", "")
                )
                service = KnowledgeService(
                    self._config.knowledge,
                    fallback_api_key=chat_fallback_key,
                    task_supervisor=self._task_supervisor,
                )
                await service.startup()
                self._knowledge_service = service
                register_knowledge_tools(service)
                # 后台增量索引: 就绪前 knowledge_search 返回"索引中", 不阻塞启动
                self._task_supervisor.create_task(
                    service.reindex(), name="knowledge-index", owner="knowledge",
                )
                logger.info("知识库服务已加载(KnowledgeService), 后台索引中")
            except Exception as e:
                self._knowledge_service = None
                try:
                    from mohobot.knowledge.tools import unregister_knowledge_tools
                    unregister_knowledge_tools()
                except Exception:
                    pass
                logger.warning(f"知识库初始化失败, 已降级: {e}")
        else:
            # 禁用/重启后禁用: 摘除上一进程周期可能残留的工具注册
            try:
                from mohobot.knowledge.tools import unregister_knowledge_tools
                unregister_knowledge_tools()
            except Exception:
                pass

        # 新闻/动态库(REQ-6): 默认关闭; 开启后只注入"已审核且未过期"的条目。
        # 初始化失败 → 降级并摘除工具(正常聊天不受影响)。
        self._news_service = None
        self._news_collector = None
        if self._config.news.enabled:
            try:
                from mohobot.news import NewsService
                from mohobot.news.tools import register_news_tools, unregister_news_tools

                news_cfg = self._config.news
                db_path = news_cfg.db_path or str(
                    Path(self._config.data_dir).resolve() / "news" / "news.db"
                )
                service = NewsService(news_cfg, db_path=db_path)
                service.open()
                self._news_service = service

                if news_cfg.tool_enabled:
                    from mohobot.news.tools import set_news_service
                    set_news_service(service)
                    register_news_tools()

                # 提示词注入: 只把已审核条目并入本轮 system prompt
                if news_cfg.inject_enabled:
                    self._llm_service._news_annotator = service.build_injection

                # B站采集器: 默认关闭, 开启后只提交待审条目
                if news_cfg.collector_enabled:
                    from mohobot.news.collector import NewsCollector

                    collector = NewsCollector(service, news_cfg)
                    await collector.start()
                    self._news_collector = collector
                logger.info(f"新闻库已加载(enabled), db={db_path}")
            except Exception as e:
                self._news_service = None
                self._news_collector = None
                try:
                    from mohobot.news.tools import unregister_news_tools
                    unregister_news_tools()
                except Exception:
                    pass
                logger.warning(f"新闻库初始化失败, 已降级: {e}")
        else:
            try:
                from mohobot.news.tools import unregister_news_tools
                unregister_news_tools()
            except Exception:
                pass

        self._plugin_system = PluginSystem(
            plugins_dir=self._config.plugins_dir,
            # 绝对路径: 插件内 data 目录按进程 cwd 解析, 启动 cwd 不对会读错文件
            data_dir=str(data_dir_abs),
            installed_dir=str(data_dir_abs / "plugins"),
        )
        self._plugin_market = MarketService(
            data_dir_abs,
            str(data_dir_abs / "plugins"),
            proxy=self._config.plugin_market_proxy,
        )
        self._plugin_system.set_task_supervisor(self._task_supervisor)
        self._plugin_system.set_song_matcher(self._song_matcher)

        # 4. Prepare plugin dependencies; activate plugins after wiring the host.
        self._plugin_system.set_admin_ids(list(self._config.admins))
        # Anysearch 实时联网搜索客户端(供插件与流水线使用)
        from mohobot.anysearch import AnySearchClient
        self._anysearch_client: AnySearchClient | None = None
        if self._config.anysearch.enabled and self._config.anysearch.api_key:
            self._anysearch_client = AnySearchClient(
                api_key=self._config.anysearch.api_key,
                base_url=self._config.anysearch.base_url,
                timeout=self._config.anysearch.timeout,
            )

        # 5. Database (会话持久化 + 面板备份/数据管理)
        if self._config.database.enabled:
            db_folder = self._config.database.folder
            if db_folder.startswith("./"):
                db_folder = str(Path(db_folder).resolve())
            self._database_manager = DatabaseManager(
                db_folder=db_folder,
                db_file=self._config.database.file,
            )

        # 6. Initialize message handler
        self._message_handler = MessageHandler(
            ws_server=None,  # Will be set after WS server creation
            context_manager=self._context_manager,
            llm_service=self._llm_service,
            plugin_system=self._plugin_system,
            data_dir=self._config.data_dir,
            reply_config=self._config.reply,
            database_manager=self._database_manager,
            image_cache=self._image_cache,
            global_config=self._config,
            song_matcher=self._song_matcher,
            emotion_manager=self._emotion_manager,
            tts_service=self._tts_service,
            persona_service=self._persona_service,
            persona_ab_service=self._persona_ab_service,
        )
        self._message_handler.set_history_barrier(self._history_barrier)

        # 7. Set up interceptors (封禁过滤放最前 — 被禁用户一切消息静默丢弃)
        from mohobot.ban import BanInterceptor, BanStore
        self._ban_store = BanStore(data_dir=self._config.data_dir)
        ban_filter = BanInterceptor(
            data_dir=self._config.data_dir,
            enabled=self._config.ban.enabled,
            admins=self._config.admins,
            store=self._ban_store,
        )
        command_handler = CommandHandler(
            context_manager=self._context_manager,
            llm_service=self._llm_service,
            ws_server=None,  # Will be set after WS server creation
            plugin_system=self._plugin_system,
            emotion_manager=self._emotion_manager,
            tts_service=self._tts_service,
            persona_service=self._persona_service,
            persona_ab_service=self._persona_ab_service,
            admins=self._config.admins,
        )
        keyword_runtime = KeywordReplyRuntime(self._bot_manager)
        keyword_filter = KeywordFilter(config_provider=keyword_runtime.current_config)
        # 拦截链: 封禁 → 插件 → 内置命令 → 关键词
        # 插件优先消费 / 命令(含别名如 /jrlp), 内置命令(/help /sess 等)兜底,
        # 未知指令节流不变; 关键词回复最后兜底普通消息。
        interceptors = [ban_filter, self._plugin_system, command_handler, keyword_filter]
        self._message_handler.set_interceptors(interceptors)

        # 8. Initialize WebSocket server
        self._ws_server = WSServer(
            bot_manager=self._bot_manager,
            host=self._config.server.host,
            port=self._config.server.port,
            max_size=self._config.server.max_size,
            task_supervisor=self._task_supervisor,
            outbound_interval=self._config.server.outbound_interval,
            outbound_maxsize=self._config.server.outbound_maxsize,
            outbound_enqueue_timeout=self._config.server.outbound_enqueue_timeout,
            access_token=getattr(self._config.server, "access_token", ""),
            data_dir=self._config.data_dir,
            global_config=self._config,
            plugin_system=self._plugin_system,
        )
        self._ws_server.set_history_barrier(self._history_barrier)

        # Wire up circular references
        self._message_handler._ws = self._ws_server
        # 归档去重的发送侧指纹登记(与 WSServer 共用同一份窗口)
        self._message_handler._sent_claims = self._ws_server._sent_claims
        command_handler._ws = self._ws_server
        # 工具(如告状 snitch)需要主动发消息/查 bot 信息: 注入 llm_service
        self._llm_service.attach_ws(self._ws_server)
        self._llm_service.attach_bot_manager(self._bot_manager)

        # TTS: 注入 ws_server 并启动合成队列 worker
        if self._tts_service is not None:
            self._tts_service.set_ws(self._ws_server)
            self._tts_service.start()

        self._ws_server.set_event_callback(self._message_handler.handle_event)

        # Activate plugins with the same injection path as reload, before accepting events.
        self._plugin_system.set_runtime_refs(
            ws_server=self._ws_server,
            bot_manager=self._bot_manager,
            anysearch_client=self._anysearch_client,
            llm_service=self._llm_service,
            emotion_manager=self._emotion_manager,
            context_manager=self._context_manager,
            persona_service=self._persona_service,
            message_handler=self._message_handler,
        )
        plugin_count = await self._plugin_system.load_plugins()
        logger.info(f"Loaded {plugin_count} plugin(s)")

        # 9. Start servers
        await self._ws_server.start()

        # 10. Start web panel
        if self._config.web_panel.enabled:
            self._web_panel = WebPanel(
                host=self._config.web_panel.host,
                port=self._config.web_panel.port,
                username=self._config.web_panel.username,
                password_hash=self._config.web_panel.password_hash,
                data_dir=self._config.data_dir,
                config_path=self._config_path,
                bot_manager=self._bot_manager,
                context_manager=self._context_manager,
                llm_service=self._llm_service,
                usage_recorder=self._usage_recorder,
                plugin_system=self._plugin_system,
                plugin_market=self._plugin_market,
                ban_store=self._ban_store,
                ban_filter=ban_filter,
                restart_callback=self.restart,
                emotion_manager=self._emotion_manager,
                tts_service=self._tts_service,
                knowledge_service=self._knowledge_service,
                news_service=self._news_service,
                history_barrier=self._history_barrier,
                persona_service=self._persona_service,
                persona_ab_service=self._persona_ab_service,
                config_update_callback=self.sync_config,
                keyword_runtime=keyword_runtime,
            )
            # Start web panel in background
            self._web_panel_task = self._task_supervisor.create_task(
                self._run_web_panel(), name="web-panel", owner="web-panel"
            )

        # 11. 周期时间压缩(把超过 age_hours 的旧对话交给 AI 总结;
        # 间隔/开关配置热生效, 每周期读取 ContextManager 最新值)
        self._context_sweep_task = self._task_supervisor.create_task(
            self._context_sweep_loop(), name="context-sweep", owner="context-sweep"
        )

        # 11.5 Bot 离线监控: 已配置 bot 连续离线超过 5 分钟时, 用在线 bot 往
        # 管理群(snitch_admin_group, 默认 1070473353)发一次聚合告警。
        # 群号每轮从 self._config 读取: WebUI 修改 snitch_admin_group 后热生效;
        # 配置为 0/负数时本轮跳过(任务保留, 改回正数即恢复告警)。
        from mohobot.services.bot_watchdog import BotOfflineWatcher

        self._offline_watchdog = BotOfflineWatcher(
            self._bot_manager,
            self._ws_server,
            group_id=lambda: getattr(self._config, "snitch_admin_group", 0) or 0,
        )
        self._task_supervisor.create_task(
            self._offline_watchdog.run(),
            name="bot-offline-watch",
            owner="bot-offline-watch",
        )

        self._running = True
        logger.info(
            f"Mohobot v{__version__} is running! "
            f"WS: ws://{self._config.server.host}:{self._config.server.port} | "
            f"Panel: http://{self._config.web_panel.host}:{self._config.web_panel.port}"
        )

        # 12. 审核面板(半独立): 未运行则拉起独立进程; mohobot 关闭不随机关闭它
        self._maybe_start_review_panel()

    def _maybe_start_review_panel(self) -> None:
        """拉起聊天记录审核面板(review/, 独立进程独立端口)。

        - review/config.yaml 不存在或 enabled=false 时不拉起
        - 端口已被监听(面板已在运行)时跳过
        - 脱离进程组启动, mohobot 退出不影响审核面板
        """
        import socket
        import subprocess

        review_dir = Path(__file__).resolve().parent / "review"
        entry = review_dir / "main.py"
        cfg_path = review_dir / "config.yaml"
        if not entry.exists():
            return

        port = 9091
        try:
            import yaml
            if not cfg_path.exists():
                logger.info("审核面板未配置(review/config.yaml 不存在), 跳过拉起")
                return
            rcfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if rcfg.get("enabled") is False:
                logger.info("审核面板 enabled=false, 跳过拉起")
                return
            port = int((rcfg.get("server") or {}).get("port", 9091))
        except Exception as e:
            logger.warning(f"审核面板配置读取失败, 跳过拉起: {e}")
            return

        probe = socket.socket()
        probe.settimeout(0.5)
        try:
            already_running = probe.connect_ex(("127.0.0.1", port)) == 0
        finally:
            probe.close()
        if already_running:
            logger.info(f"审核面板已在运行(端口 {port}), 跳过拉起")
            return

        kwargs: dict[str, Any] = dict(
            cwd=str(review_dir.parent),
            stdin=subprocess.DEVNULL,
        )
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        try:
            log_fh = open(review_dir / "panel.log", "ab")
            kwargs["stdout"] = log_fh
            kwargs["stderr"] = log_fh
            subprocess.Popen([sys.executable, str(entry)], **kwargs)
            logger.info(f"审核面板已拉起: 端口 {port} (独立进程, 日志 review/panel.log)")
        except Exception as e:
            logger.warning(f"审核面板拉起失败: {e}")

    async def sync_config(self, config: GlobalConfig) -> None:
        """Apply mutable settings without replacing shared configuration references."""
        from copy import deepcopy
        from dataclasses import fields, is_dataclass

        if self._config is None:
            return
        if self._llm_service is not None:
            await self._llm_service.sync_config(config)
        for field in fields(config):
            if field.name == "llm":
                continue
            value = getattr(config, field.name)
            current = getattr(self._config, field.name)
            if is_dataclass(current):
                for nested in fields(current):
                    setattr(current, nested.name, deepcopy(getattr(value, nested.name)))
            else:
                setattr(self._config, field.name, deepcopy(value))
        if self._message_handler is not None:
            self._message_handler.sync_config(self._config)
        if self._tts_service is not None:
            self._tts_service.sync_config(config.tts)
        if self._knowledge_service is not None:
            await self._knowledge_service.sync_config(config.knowledge)
        if getattr(self, "_news_service", None):
            self._news_service.sync_config(config.news)
        logger.info("Runtime configuration synchronized")

    async def restart(self) -> None:
        """Restart the service in-process: shutdown then re-startup."""
        if getattr(self, "_shutting_down", False):
            raise RuntimeError("Mohobot shutdown is already in progress; retry restart later")
        logger.info("Restarting Mohobot...")
        await self.shutdown()
        await self.startup()
        logger.info("Mohobot restarted successfully")

    def _drain_song_matcher(self) -> bool:
        """Detach the active matcher but retain an unfinished builder for retry."""
        if self._retiring_song_matcher is None:
            self._retiring_song_matcher = self._song_matcher
            self._song_matcher = None
        self._song_info_service = None
        matcher = self._retiring_song_matcher
        if matcher is None:
            return True
        try:
            drained = matcher.close(timeout=5.0)
        except Exception as exc:
            logger.debug(f"song matcher close failed: {exc}")
            return False
        if drained:
            self._retiring_song_matcher = None
        return bool(drained)

    def _make_song_annotator(self):
        """构造 legacy 路径用的歌曲注解回调(event → 注解文本)。

        注入预算(annotation_max_chars)与模糊匹配阈值(min_confidence)取自
        music_knowledge 配置; 预算 > 0 时只给介绍摘要 + 歌词命中片段。
        """
        matcher = self._song_matcher

        async def annotator(event, bot_id: str = "?") -> str:
            if matcher is None:
                return ""
            try:
                from mohobot.utils.cq_code import extract_plain_text
                text = (extract_plain_text(event.message) or "").strip()
                if not text:
                    return ""
                match = matcher.match(text)
                if match is None:
                    return ""
                music_cfg = (self._config.music_knowledge or {}) if self._config else {}
                injection = music_cfg.get("injection") or {}
                max_chars = int(injection.get("max_chars", 1200) or 0)
                context_lines = int(injection.get("lyric_context_lines", 4) or 0)
                annotation = match.build_annotation(
                    max_chars=max_chars, lyric_context_lines=context_lines,
                )
                # [inject] 可观测性日志: 记录命中对象与注入规模(不记正文,
                # 正文动辄上千字会刷屏; 内容去 history 按时间戳对)。
                # bot_id 由 LLMService._build_messages 的外层上下文传入
                # (MessageEvent 没有 bot_id 属性); 歌名/歌手用 !r 转义,
                # 防止库内文本伪造额外日志行。
                chat = f"group:{event.group_id}" if getattr(event, "group_id", None) \
                    else f"private:{getattr(event, 'user_id', '?')}"
                logger.info(
                    f"[inject] bot={bot_id} chat={chat} "
                    f"song={match.name!r} singer={match.detail.get('singers', '?')!r} "
                    f"conf={match.confidence:.2f}({match.reason}) "
                    f"chars={len(annotation)} lyric_lines={context_lines}"
                )
                return annotation
            except Exception as e:
                logger.debug(f"歌曲注解失败: {e}")
                return ""

        return annotator

    def _emotion_bot_name(self, bot_id: str) -> str:
        """情感系统用的 bot 昵称(专家 prompt / 文本净化), 兜底 "AI"。"""
        if self._bot_manager:
            instance = self._bot_manager.get(bot_id)
            if instance is not None and instance.config:
                return (instance.config.nickname or "").strip() or "AI"
        return "AI"

    async def _run_web_panel(self) -> None:
        """Run the web panel (wraps uvicorn)."""
        try:
            await self._web_panel.start()
        except Exception as e:
            logger.error(f"Web panel failed: {e}")

    async def _context_sweep_loop(self) -> None:
        """周期时间压缩后台任务: 按配置间隔扫描全部会话, 压缩超龄旧对话。

        间隔与开关每周期从 ContextManager 读取(WebUI 保存后热生效);
        压缩本身不阻塞新消息路径(与 append 并发时靠文件锁+头部比对守卫)。
        """
        while True:
            cm = self._context_manager
            interval = getattr(cm, "sweep_interval_minutes", 30) if cm is not None else 30
            try:
                await asyncio.sleep(max(1, int(interval)) * 60)
            except asyncio.CancelledError:
                break
            if cm is None or not getattr(cm, "sweep_enabled", True):
                continue
            try:
                await cm.sweep_all_sessions()
            except Exception as e:
                logger.warning(f"周期时间压缩扫描失败: {e}")

    async def shutdown(self) -> None:
        """Gracefully shut down all components."""
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        self._shutdown_retry_required = True
        try:
            await self._shutdown_components()
            self._shutdown_retry_required = False
        finally:
            self._shutting_down = False

    async def _shutdown_components(self) -> None:
        logger.info("Shutting down Mohobot...")
        self._running = False
        if self._plugin_system:
            self._plugin_system.close_admission()

        # Keep failed resources reachable for retry, and never close a completed
        # resource twice just because a different stage (for example flush) failed.
        completed = self._shutdown_completed
        errors: list[tuple[str, Exception]] = []

        async def stage(name, resource, close):
            if resource is None or completed.get(name) is resource:
                return
            try:
                pending = await close()
                if isinstance(pending, set) and pending:
                    raise TimeoutError(f"shutdown stage {name} still has running tasks; retry shutdown")
            except Exception as exc:
                errors.append((name, exc))
                logger.error("Shutdown stage {} incomplete; continuing cleanup: {}", name, exc)
            else:
                completed[name] = resource

        # A timed-out song builder keeps its existing retry owner; it must not be
        # replaced by the next startup while the old thread is still writing.
        if not self._drain_song_matcher():
            logger.warning(
                "歌曲索引构建线程未在 5.0s 内退出, "
                "保留 matcher 引用供重启前继续排空"
            )

        async def stop_panel():
            if self._web_panel:
                await self._web_panel.stop()
            task = getattr(self, "_web_panel_task", None)
            if task is not None:
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except asyncio.TimeoutError:
                    logger.warning("Web panel task did not exit in time, cancelling")
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                except (asyncio.CancelledError, Exception):
                    pass
                self._web_panel_task = None
            self._web_panel = None

        panel = self._web_panel or getattr(self, "_web_panel_task", None)
        await stage("panel", panel, stop_panel)

        # Hooks retire before transports; a failed hook must not prevent the
        # remaining core cleanup, and the old generation stays available to retry.
        if self._plugin_system:
            await stage("plugins", self._plugin_system, self._plugin_system.shutdown_plugins)
        supervisor = self._task_supervisor
        for owner in ("plugins", "context-sweep", "bot-offline-watch"):
            await stage(
                f"tasks:{owner}", supervisor,
                lambda owner=owner: supervisor.cancel_owner(owner),
            )
        self._offline_watchdog = None

        # Persistence errors are reported only after unrelated services stop.
        # Do not discard the retired manager or its dirty set on failure.
        if self._emotion_manager:
            await stage("emotion", self._emotion_manager, self._emotion_manager.shutdown)
        if self._tts_service:
            await stage("tts", self._tts_service, self._tts_service.stop)
        await stage("tasks:knowledge", supervisor, lambda: supervisor.cancel_owner("knowledge"))
        if self._knowledge_service:
            await stage("knowledge", self._knowledge_service, self._knowledge_service.close)

        # Keep the existing best-effort news teardown and tool unregister policy.
        if self._news_collector:
            try:
                await self._news_collector.stop()
            except Exception as exc:
                logger.debug(f"news collector stop failed: {exc}")
            self._news_collector = None
        if self._news_service:
            try:
                self._news_service.close()
            except Exception as exc:
                logger.debug(f"news service close failed: {exc}")
            self._news_service = None
        try:
            from mohobot.news.tools import unregister_news_tools, set_news_service
            unregister_news_tools()
            set_news_service(None)
        except Exception:
            pass

        for name, resource, method in (
            ("ws", self._ws_server, "stop"),
            ("llm", self._llm_service, "close"),
            ("images", self._image_cache, "close"),
            ("history", self._message_handler, "close"),
            ("usage", self._usage_recorder, "close"),
        ):
            if resource is not None:
                await stage(name, resource, getattr(resource, method))
        await stage("supervisor", supervisor, supervisor.shutdown)
        if errors:
            # Preserve the existing priority of core errors over plugin failures,
            # while retaining every stage in logs and on the primary exception.
            name, error = next((item for item in errors if item[0] != "plugins"), errors[0])
            for other_name, other_error in errors:
                if other_error is not error:
                    error.add_note(f"shutdown stage {other_name} also failed: {other_error!r}")
            raise error
        logger.info("Mohobot shutdown complete.")

    async def run_forever(self) -> None:
        """Run until a shutdown signal is received."""
        stop_event = asyncio.Event()

        def _signal_handler():
            logger.info("Received shutdown signal")
            stop_event.set()

        # Platform-specific signal handling
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, _signal_handler)
                except (NotImplementedError, RuntimeError):
                    pass
        else:
            # Windows (Python 3.8+): SIGINT / SIGTERM / SIGBREAK supported
            sigs = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):
                sigs.append(signal.SIGBREAK)
            for sig in sigs:
                try:
                    loop.add_signal_handler(sig, _signal_handler)
                except (NotImplementedError, RuntimeError):
                    pass

        try:
            await stop_event.wait()
        except KeyboardInterrupt:
            pass
        finally:
            await self.shutdown()


def main():
    """Entry point."""
    config_path = os.environ.get("MOHOBOT_CONFIG", "./config/global.yaml")

    # Set up logging first
    setup_logger(log_dir="./logs")

    app = MohobotApplication(config_path=config_path)

    async def _run() -> None:
        # IMPORTANT: startup + run_forever must share ONE event loop.
        # Using two separate asyncio.run() calls kills all servers when
        # the first loop closes (the web panel task is cancelled mid-startup
        # and the WS server is bound to a dead loop).
        await app.startup()
        await app.run_forever()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
