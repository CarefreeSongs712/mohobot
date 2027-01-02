"""Central message processing pipeline.

Flow:
  1. Receive raw OneBot event
  2. Archive to history/ (JSONL)
  3. External-service group gate (all group events), then classify/dispatch
  4. Message ban precheck → perception/merged reply/observe → mention gate
  5. Interceptors run in registered order (ban commands keep their exceptions)
  6. Context load → LLM streaming → reply-quote first chunk → subsequent chunks
  7. Save context after streaming completes
"""

from __future__ import annotations

import asyncio
import math
import random
import time as time_module
from collections import OrderedDict
from typing import Any

from loguru import logger

from mohobot.ban.ban_filter import BanInterceptor
from mohobot.models.onebot import (
    Event,
    GroupMessageEvent,
    MessageEvent,
    MetaEvent,
    NoticeEvent,
    PrivateMessageEvent,
    RequestEvent,
)
from mohobot.file_store import JSONLWriter
from mohobot.history_dedup import message_signature
from mohobot.models.config import is_external_service_group
from mohobot.utils.llm_diagnostic import LLMDiagnostic
from mohobot.utils.cq_code import (
    extract_at_targets, extract_plain_text, extract_reply_id, message_segments,
)


class MessageHandler:
    """Orchestrates the message processing pipeline.

    Flow:
      1. Receive raw OneBot event
      2. Archive to history/ (JSONL raw event log)
      3. External-service / plugin-disabled group gate (all group events), then classify/dispatch
      4. Message ban precheck → perception/merged reply/observe → mention gate
      5. Interceptors run in registered order (ban commands keep their exceptions)
      6. Legacy path: Context load → LLM streaming → reply-quote first chunk
      7. Save context after reply completes
    """

    def __init__(
        self,
        ws_server,
        context_manager,
        llm_service,
        plugin_system,
        data_dir: str = "./data",
        reply_config=None,
        database_manager=None,
        image_cache=None,
        global_config=None,
        song_matcher=None,
        emotion_manager=None,
        tts_service=None,
        persona_service=None,
        persona_ab_service=None,
    ):
        self._persona_ab = persona_ab_service
        self._ws = ws_server
        self._persona_service = persona_service
        self._ctx_mgr = context_manager
        self._llm = llm_service
        self._plugins = plugin_system
        self._data_dir = data_dir
        self._interceptors: list = []  # Ordered list of interceptors
        self._command_handler = None  # CommandHandler 引用(set_interceptors 时捕获)
        self._ban_interceptor = None  # BanInterceptor 引用(归档后只做消息策略检查)
        self._global_config = global_config  # 与 main/WS/LLM 共用, sync_config 原位更新
        self._writer_registry: dict[str, JSONLWriter] = {}
        # 群合并归档的去重窗口: {group_id: OrderedDict[mid, None]}
        self._group_mid_window: dict[Any, OrderedDict] = {}
        # 跨账号内容指纹窗口: {group_id: OrderedDict[(sender, time, sig), set[bot_id]]}
        # (message_id 按账号分配的协议端上, 同一条群消息的多份推送靠这个去重)
        self._group_fp_window: dict[str, OrderedDict] = {}
        # 发送侧指纹登记: 供入站归档识别"这是我方发言的副本"(WSServer 注入)
        self._sent_claims = None
        # 全局歌曲匹配器(识别 + 注解; 未注入时降级)
        self._song_matcher = song_matcher
        # 情感系统(注入 + 后台分析; 未启用时为 None)
        self._emotion = emotion_manager
        # TTS 语音服务(未启用/初始化失败时为 None)
        self._tts = tts_service

        self._db = database_manager
        # 图片缓存(下载 + phash 去重 + 描述缓存)
        self._image_cache = image_cache

        # Reply behavior from global config (stream/segment/delay/quote)
        if reply_config is None:
            from mohobot.models.config import ReplyConfig
            reply_config = ReplyConfig()
        self._sync_reply_config(reply_config)

        # Image rate-limiting: track last image time per (bot_id, user_id)
        self._last_image_time: dict[str, float] = {}
        self._image_cooldown = 10.0  # seconds

        # 群聊最近消息缓冲: f"{bot_id}:{group_id}" -> [{"user_id","name","content","time"}, ...]
        # 仅保存在内存, 生成回复时临时注入 prompt(不写入 context, 不参与 AI 总结)。
        # 条数取全局配置 group_recent_msgs_count(0 = 关闭)。
        if global_config is not None:
            self._group_recent_count = max(0, int(getattr(global_config, "group_recent_msgs_count", 10)))
        else:
            self._group_recent_count = 10
        self._group_recent_msgs: dict[str, list[dict]] = {}

        # 环境感知缓存: {(bot_id, chat_type, chat_id): 感知文本}
        # 每次收到消息时从插件收集, 附加到 LLM 回复请求(不写入 context)
        self._perception_text: dict[tuple, str] = {}

        # 私聊自动回复判定: 重复文本追踪 {(bot_id, user_id): {text, time, count}}
        # (仅内存; 连续 REPEAT_LIMIT 条相同文本且相邻间隔 < REPEAT_WINDOW 秒判定为自动回复)
        self._repeat_state: dict[tuple[str, int], dict] = {}

        # 引用消息解析缓存(实例级; 见 _quote_cache 注记)
        self._quote_cache: dict[str, tuple[float, str | None]] = {}

    def _sync_reply_config(self, reply_config) -> None:
        """更新构造时复制的回复参数(不能只更新 GlobalConfig.reply)。"""
        self._segment_reply = reply_config.segment_reply
        self._strip_english_fillers = bool(
            getattr(reply_config, "strip_english_fillers", True)
        )
        self._ooc_guard = bool(getattr(reply_config, "ooc_guard_enabled", True))
        self._seg_min_len = reply_config.segment_min_len
        self._seg_max_len = reply_config.segment_max_len
        self._seg_delay_min = reply_config.segment_delay_min
        self._seg_delay_max = reply_config.segment_delay_max
        self._reply_quote = reply_config.reply_quote
        self._stream = reply_config.stream

    def sync_config(self, config) -> None:
        """由 main 在配置保存后同步运行配置; 保持已有共享对象的身份。

        若传入重新加载的 GlobalConfig, 将字段原位复制到共享对象, 而不是
        替换 _global_config 引用; 同时刷新回复参数、最近消息上限及命令权限。
        """
        shared = getattr(self, "_global_config", None)
        if shared is None:
            self._global_config = shared = config
        elif shared is not config:
            for name, value in vars(config).items():
                setattr(shared, name, value)

        reply_config = getattr(shared, "reply", None)
        if reply_config is not None:
            self._sync_reply_config(reply_config)
        self._group_recent_count = max(
            0, int(getattr(shared, "group_recent_msgs_count", 10))
        )
        buffers = getattr(self, "_group_recent_msgs", None)
        if buffers is not None:
            if self._group_recent_count == 0:
                buffers.clear()
            else:
                for buf in buffers.values():
                    del buf[:-self._group_recent_count]

        admins = getattr(shared, "admins", None)
        command_handler = getattr(self, "_command_handler", None)
        if command_handler is not None and admins is not None:
            # CommandHandler 无 sync_config; _is_admin 按字符串查询 set[str]。
            command_handler._admins = {str(a) for a in admins}
        ban_interceptor = self._get_ban_interceptor()
        if ban_interceptor is not None:
            ban_interceptor.sync_config(
                enabled=getattr(getattr(shared, "ban", None), "enabled", None),
                admins=admins,
            )

    def _get_ban_interceptor(self) -> BanInterceptor | None:
        """取消息策略拦截器; 兼容 __new__ 构造且只设置拦截链的最小桩。"""
        interceptor = getattr(self, "_ban_interceptor", None)
        if interceptor is not None:
            return interceptor
        return next(
            (i for i in getattr(self, "_interceptors", [])
             if isinstance(i, BanInterceptor)), None
        )

    def set_interceptors(self, interceptors: list) -> None:
        """Set the ordered interceptor chain."""
        self._interceptors = interceptors
        self._ban_interceptor = next(
            (i for i in interceptors if isinstance(i, BanInterceptor)), None
        )
        # 保留 CommandHandler 引用(合并回复按 bot 逐个执行内置命令用)
        from mohobot.interceptors.command_handler import CommandHandler
        self._command_handler = next(
            (i for i in interceptors if isinstance(i, CommandHandler)), None
        )
        logger.info(f"MessageHandler: {len(interceptors)} interceptor(s) registered")

    async def handle_event(self, bot_id: str, event: Event, raw: dict[str, Any]) -> None:
        """Entry point for all incoming events."""
        try:
            # Step 1: Archive to history (if it's a message event)
            if isinstance(event, MessageEvent):
                try:
                    await self._archive_event(bot_id, event, raw)
                except Exception as archive_exc:
                    # 归档失败(如协议端发来含孤立代理对的坏文本导致 UTF-8 编码错)
                    # 不能吞掉整条消息的后续处理: 封禁/gate/LLM 仍要执行。
                    logger.warning(
                        f"归档失败(消息处理继续): bot={bot_id}, "
                        f"{type(archive_exc).__name__}: {archive_exc}"
                    )

            # Archive messages first, then gate all group events (including
            # notices/requests and extension events) before any downstream hooks.
            # Temporary/private messages may carry group metadata: never gate them.
            group_id = getattr(event, "group_id", None) or raw.get("group_id")
            private_event = (
                isinstance(event, PrivateMessageEvent)
                or raw.get("message_type") == "private"
                or (isinstance(event, RequestEvent) and event.request_type == "friend")
            )
            if not private_event and group_id:
                if self._is_external_service_group(group_id):
                    logger.debug(
                        f"Skipping external-service group event: "
                        f"bot={bot_id}, group={group_id}, type={event.post_type}"
                    )
                    return
                if self._group_disabled(group_id):
                    logger.debug(
                        f"Skipping plugin-disabled group event: "
                        f"bot={bot_id}, group={group_id}, type={event.post_type}"
                    )
                    return

            # Step 2: Classify and dispatch
            if isinstance(event, MessageEvent):
                await self._handle_message(bot_id, event, raw)
            elif isinstance(event, NoticeEvent):
                await self._handle_notice(bot_id, event, raw)
            elif isinstance(event, RequestEvent):
                await self._handle_request(bot_id, event, raw)
            elif isinstance(event, MetaEvent):
                await self._handle_meta(bot_id, event, raw)
            else:
                logger.debug(f"Unhandled event type from bot {bot_id}: {raw.get('post_type')}")
        except Exception as e:
            logger.exception(f"Error handling event from bot {bot_id}: {e}")

    async def _archive_event(self, bot_id: str, event: MessageEvent, raw: dict) -> None:
        """Write raw event to history JSONL.

        群聊合并存储: 所有 bot 收到的群消息写进同一个
        data/history/group/{群号}.jsonl, 写入时去重(同一条群消息会经每个
        bot 的连接各推送一次), 行内 bot_id 标注接收 bot; 私聊仍按 bot 分目录
        (不同 bot 与同一用户的私聊是不同对话)。
        群聊只写合并布局; 旧的 per-bot 布局({bot_id}/group/)已停止写入,
        仅 review 读侧保留对存量文件的兼容。
        """
        # 维护窗口内跳过归档: 宁可这段消息不归档, 也不写进即将被删除/替换的
        # 旧 inode(否则静默丢失, 见 issue #8)。
        if self._history_frozen():
            logger.debug("history 维护中, 跳过归档")
            return
        if isinstance(event, PrivateMessageEvent):
            file_path = f"{self._data_dir}/history/{bot_id}/private/{event.user_id}.jsonl"
            await self._get_or_create_writer(file_path).append(raw)
        elif isinstance(event, GroupMessageEvent):
            group_id = event.group_id
            if self._claim_group_message(group_id, raw, bot_id):
                payload = dict(raw)
                payload["bot_id"] = bot_id
                file_path = f"{self._data_dir}/history/group/{group_id}.jsonl"
                await self._get_or_create_writer(file_path).append(payload)
        else:
            return

    # 群合并归档的去重窗口(每群保留最近 N 条): 重复推送只发生在
    # 多 bot 同时收到同一条群消息(毫秒级间隔)与重连重推(秒级), 窗口足够覆盖;
    # 窗口仅存内存, 重启后理论上有一次重复写入的可能, 消费方(review)读侧仍
    # 按 message_id 兜底去重。
    _GROUP_MID_WINDOW = 2048

    def _claim_group_mid(self, group_id, message_id: str) -> bool:
        """认领群合并归档的 message_id: True=首次(应写入), False=重复(跳过)。

        纯同步操作(检查与登记之间无 await), 多 bot 派发任务并发调用时天然
        互斥, 无需加锁。无 message_id 的消息无法去重, 恒返回 True。
        """
        if not message_id:
            return True
        window = self._group_mid_window.setdefault(group_id, OrderedDict())
        if message_id in window:
            return False
        window[message_id] = None
        if len(window) > self._GROUP_MID_WINDOW:
            window.popitem(last=False)
        return True

    def _claim_group_message(self, group_id, raw: dict, bot_id: str = "") -> bool:
        """判断一条群消息是否应写入合并归档: True=写入, False=重复跳过。

        三步判据:

        1. 发送侧登记 —— bot 自己的发言已由 WSServer 以 ``message_sent``
           归档, 其他 bot 收到的同内容副本不再写入。
        2. ``message_id`` —— 单账号场景下精确(重连重推、多连接同账号)。
        3. 跨账号指纹 ``(发送者, 时间, 消息段类型, 文本)`` —— NapCat 的
           ``message_id`` 按账号分配, 同一条消息经不同 bot 推送时 id 不同,
           仅靠第 2 级会把一条消息写成 N 行。

        第 3 级按 **bot 账号** 记账: 同一条物理消息每个账号只会收到一次,
        因此"该指纹已由**别的**账号写入"才是重复。同一账号再次收到同样
        内容(用户同一秒连发两条相同文本)属于新消息, 必须保留。

        检查与登记之间无 await, 多 bot 协程并发调用时天然互斥。
        """
        sender = str(raw.get("user_id") or "")
        # 1) 我这句发言的入站副本(发送侧按宽松指纹登记)
        claims = getattr(self, "_sent_claims", None)
        if claims is not None:
            loose = message_signature(raw.get("message"))
            if claims.matches(group_id, sender, loose):
                return False
        # 2) 同一账号的 message_id 重复(重连重推)
        message_id = str(raw.get("message_id") or "")
        if message_id and not self._claim_group_mid(group_id, message_id):
            return False
        # 3) 跨账号: 同一内容已由别的 bot 归档过
        signature = message_signature(raw.get("message"), strict=True)
        return self._claim_group_fingerprint(group_id, sender, raw, signature, bot_id)

    def _claim_group_fingerprint(
        self, group_id, sender: str, raw: dict, signature: tuple, bot_id: str = "",
    ) -> bool:
        """按 (发送者, 时间, 内容指纹) 记账; 别的 bot 已写过才判重复。

        时间取原始 ``time``(秒)。多账号推送同一条消息时该值一致(生产实测)。
        无 time 的消息退回消息 id 判重, 不参与指纹记账。
        """
        try:
            ts = int(raw.get("time") or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts <= 0:
            return True
        key = (sender, ts, signature)
        windows = getattr(self, "_group_fp_window", None)
        if windows is None:
            windows = self._group_fp_window = {}
        window = windows.setdefault(str(group_id), OrderedDict())
        seen_bots = window.get(key)
        if seen_bots is not None and bot_id not in seen_bots:
            # 别的账号已经归档过这条消息 → 本账号收到的是同一条的推送
            return False
        if seen_bots is None:
            seen_bots = window[key] = set()
        else:
            window.move_to_end(key)
        seen_bots.add(bot_id)
        if len(window) > self._GROUP_MID_WINDOW:
            window.popitem(last=False)
        return True

    # ── 历史维护屏障 (issue #8) ──────────────────────────────

    def set_history_barrier(self, barrier) -> None:
        """注入历史维护屏障: 冻结期间跳过归档写入, 并注册 writer 关闭回调。

        热清理/恢复 history 目录时, 旧的 JSONLWriter 仍持有已 unlink 的 inode,
        继续写入会让消息静默丢失(issue #8 第 1 点)。屏障由 Web 面板在维护
        前后成对调用, 负责关句柄 + 冻结写入。
        """
        self._history_barrier = barrier
        if barrier is not None:
            barrier.register_closer(self.close_history_writers)

    async def close_history_writers(self) -> None:
        """退休并排空全部 history writer; 解冻后的事件使用新 writer。"""
        writers = list(self._writer_registry.items())
        for _path, writer in writers:
            writer.retire()
        self._writer_registry.clear()
        cancelled = None
        for path, writer in writers:
            try:
                await writer.close()
            except asyncio.CancelledError as exc:
                # close has drained this writer. Finish the others before
                # freeze rolls back its flag and permits fresh archive owners.
                cancelled = exc
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"关闭 history writer 失败({path}): {exc}")
        logger.info(f"[History] 已关闭 {len(writers)} 个 history writer")
        if cancelled is not None:
            raise cancelled

    def _history_frozen(self) -> bool:
        barrier = getattr(self, "_history_barrier", None)
        return bool(barrier is not None and barrier.frozen)

    def _get_or_create_writer(self, file_path: str) -> JSONLWriter:
        """Get or create a JSONLWriter for the given path."""
        if file_path not in self._writer_registry:
            self._writer_registry[file_path] = JSONLWriter(file_path)
        return self._writer_registry[file_path]

    def _is_external_service_group(self, group_id) -> bool:
        """Whether the group is reserved for an external service."""
        cfg = getattr(self, "_global_config", None)
        return is_external_service_group(
            group_id, getattr(cfg, "external_service_groups", ()) if cfg else ()
        )

    def _group_llm_excluded(self, group_id) -> bool:
        """该群是否被已启用插件排除 LLM 聊天回复(命中则跳过聊天链与 ping)。"""
        plugins = getattr(self, "_plugins", None)
        checker = getattr(plugins, "group_llm_excluded", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(group_id))
        except Exception as exc:
            logger.error(f"Plugin group_llm_excluded check failed: {exc}")
            return False

    def _group_disabled(self, group_id) -> bool:
        """该群是否被已启用插件完全禁用(所有群事件与出站群消息都拦)。"""
        plugins = getattr(self, "_plugins", None)
        checker = getattr(plugins, "group_disabled", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(group_id))
        except Exception as exc:
            logger.error(f"Plugin group_disabled check failed: {exc}")
            return False

    async def _should_respond_to_group(self, bot_id: str, event: GroupMessageEvent) -> bool:
        """Check if the bot should respond in a group setting.

        Returns True ONLY if:
          - The message starts with command prefix (/)
          - The bot is @mentioned DIRECTLY (by its own QQ, not @all)
          - The message is a reply (quote) of a message the BOT ITSELF sent
        """
        # Always respond to commands
        text = extract_plain_text(event.message)
        if text.startswith("/"):
            return True
        # ping/PONG: 群聊不 @ 也回复(全局功能, 无需斜杠)
        if text.strip().lower() == "ping":
            return True

        # Direct @mention of the bot (bot_id 是内部编号, @ 的是绑定 QQ)
        instance = None
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
        bot_qq = str(instance.qq) if instance else bot_id
        if event.is_mentioned(bot_qq):
            return True

        # Reply quoting the bot's own message
        if await self._is_reply_to_bot(bot_id, event):
            return True

        return False

    def _mentioned_bot_ids(self, event: GroupMessageEvent) -> set[str]:
        """消息里被 @ 的、已绑定且在线的 bot_id 集合。

        群聊多 bot 共用一条消息: 用户 @ 了某只(或几只)bot 时, 只有它们应当
        执行指令; 没有被 @ 的 bot 静默跳过。@全体不算点名任何 bot。
        """
        if not (self._ws and getattr(self._ws, "_bot_manager", None)):
            return set()
        targets = extract_at_targets(event.message)
        if not targets:
            return set()
        try:
            return self._ws._bot_manager.bot_ids_for_qqs(targets)
        except Exception as e:  # noqa: BLE001 - 判定失败不应中断主链
            logger.debug(f"解析被 @ 的 bot 失败: {e}")
            return set()

    @staticmethod
    def _leading_at_targets(event: GroupMessageEvent) -> list[str]:
        """消息开头、首个非空白文本段之前的 @ 目标 QQ 号。

        开头可带引用/图片/表情等段；一旦出现正文，后面的 at 段视为指令参数
        (例如 ``/ban @某人``)，不当作对某个 bot 的点名。``@全体`` 忽略。
        """
        targets: list[str] = []
        for seg in message_segments(event.message):
            seg_type = seg.get("type")
            data = seg.get("data") or {}
            if seg_type == "text":
                text = data.get("text")
                if isinstance(text, str) and text.strip():
                    break
                continue
            if seg_type != "at":
                continue
            qq = str(data.get("qq") or "").strip()
            if qq.isdigit() and qq not in targets:
                targets.append(qq)
        return targets

    def _bot_qq_for_event(self, bot_id: str, event: GroupMessageEvent) -> str:
        instance = None
        if self._ws and getattr(self._ws, "_bot_manager", None):
            instance = self._ws._bot_manager.get(bot_id)
        if instance is not None:
            qq = str(getattr(instance, "qq", "") or "")
            if qq and qq != "0":
                return qq
        return str(getattr(event, "self_id", "") or "")

    def _mention_restricts_command(
        self, bot_id: str, event: GroupMessageEvent,
    ) -> bool:
        """该指令是否应因"@ 了别的具体目标而不是我"被跳过。

        规则: 群消息开头 @ 了任意具体 QQ(包括其他框架的 bot 或普通成员)时,
        只由被 @ 的 bot 执行(@ 多只则各自执行); 未被 @ 的 bot 一律跳过。
        没有开头 @ 目标时，保留旧的"@ 了已绑定 bot(任意位置)才定向"规则，
        避免破坏 ``/ban @某人`` 这类把 @ 当参数的命令。@全体不算点名。
        """
        targets = self._leading_at_targets(event)
        if targets:
            return self._bot_qq_for_event(bot_id, event) not in targets
        mentioned = self._mentioned_bot_ids(event)
        if not mentioned:
            return False
        if bot_id in mentioned:
            return False
        return True

    async def _is_reply_to_bot(self, bot_id: str, event: GroupMessageEvent) -> bool:
        """Check if the message quotes a message that the bot itself sent.

        Uses the sent-message tracking on BotInstance: a reply only counts
        if its quoted message_id matches one the bot has sent in this group.
        """
        instance = None
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
        if instance is None:
            return False

        reply_id = extract_reply_id(event.message)
        return bool(reply_id and instance.is_my_message("group", event.group_id, reply_id))

    async def _check_image_rate_limit(self, bot_id: str, event: PrivateMessageEvent, raw: dict) -> bool:
        """Check if images should be stripped due to rapid-fire image sending.

        Returns True if images were removed (rate-limited), False otherwise.
        """
        from mohobot.utils.cq_code import extract_image_urls

        image_urls = extract_image_urls(event.message)
        if not image_urls:
            return False

        key = f"{bot_id}:{event.user_id}"
        now = time_module.time()
        last_time = self._last_image_time.get(key, 0)

        if now - last_time < self._image_cooldown:
            # Rate-limited: strip images from the message, keep text only
            logger.debug(f"Image rate-limited for {key}: {now - last_time:.1f}s since last image")
            return True

        self._last_image_time[key] = now
        return False

    # ── 私聊自动回复判定 ──
    # QQ 自动回复无统一结构化标记(生产实测): 有的形态文本带「[自动回复]」前缀
    # (raw_message 里是 CQ 转义 &#91;自动回复&#93;), 有的是 QQ 预设文案纯文本
    # (如"我在线的，马上回消息")。因此除前缀外辅以"连续重复"启发式。
    _AUTO_REPLY_PREFIX = "[自动回复]"
    _AUTO_REPLY_REPEAT_LIMIT = 3
    _AUTO_REPLY_REPEAT_WINDOW = 300.0  # 秒

    def _ignore_auto_reply_enabled(self) -> bool:
        """从共享 GlobalConfig 读取开关; main 保存配置后用 sync_config 同步。"""
        return bool(getattr(getattr(self, "_global_config", None), "ignore_auto_reply", True))

    def _is_auto_reply(self, bot_id: str, event: PrivateMessageEvent) -> bool:
        """判定私聊消息是否自动回复(仅私聊路径调用)。

        规则 1: 文本以「[自动回复]」开头。
        规则 2: 同一 (bot_id, user_id) 连续 _AUTO_REPLY_REPEAT_LIMIT 条相同文本,
        且相邻间隔 < _AUTO_REPLY_REPEAT_WINDOW 秒(任一间隔超窗即重置计数)。
        """
        text = extract_plain_text(event.message)
        if text.startswith(self._AUTO_REPLY_PREFIX):
            return True
        if not text:
            return False

        now = time_module.time()
        key = (bot_id, event.user_id)
        state = self._repeat_state.get(key)
        if (
            state is None
            or state["text"] != text
            or now - state["time"] >= self._AUTO_REPLY_REPEAT_WINDOW
        ):
            self._repeat_state[key] = {"text": text, "time": now, "count": 1}
            return False
        state["time"] = now
        state["count"] += 1
        return state["count"] >= self._AUTO_REPLY_REPEAT_LIMIT

    async def _handle_message(self, bot_id: str, event: MessageEvent, raw: dict) -> None:
        """Process a message event through the pipeline."""
        from copy import copy

        # Only this request's copy may be changed by rate limits/image lookup.
        # Keep the received event and raw archive representation untouched.
        event = copy(event)
        text_preview = extract_plain_text(event.message)[:80]
        logger.info(
            f"Message from bot={bot_id}, user={event.user_id}, "
            f"type={event.message_type}, text='{text_preview}'"
        )

        # 插件完全禁用群: 归档之后立即退出, 不走封禁/AB/感知/合并/观察/命令/LLM。
        # handle_event 已对群事件统一拦截; 这里兜住直接调用 _handle_message 的路径。
        if isinstance(event, GroupMessageEvent) and self._group_disabled(event.group_id):
            logger.debug(
                f"Skipping plugin-disabled group message: bot={bot_id}, group={event.group_id}"
            )
            return

        # 归档已在 handle_event 完成: 在任何观察/感知/合并/图片/LLM 前统一封禁。
        # 这里只判断消息策略, 不执行命令; 封禁命令跳过旁路消费后交原拦截链。
        ban_interceptor = self._get_ban_interceptor()
        if ban_interceptor is not None and await ban_interceptor.precheck(event):
            return
        ban_command = (
            ban_interceptor is not None and ban_interceptor.is_ban_command(event)
        )
        if (
            ban_command and isinstance(event, GroupMessageEvent)
            and self._mention_restricts_command(bot_id, event)
        ):
            logger.debug(f"封禁指令定向给被 @ 的目标, {bot_id} 跳过 (group={event.group_id})")
            return

        # A/B commands bypass repeat filtering, perception/plugins/emotion and LLM context.
        ab_text = extract_plain_text(event.message).strip()
        if ab_text.split(maxsplit=1)[0:1] and ab_text.split(maxsplit=1)[0].lower() == "/ab" and getattr(self, "_persona_ab", None) is not None:
            if (
                isinstance(event, GroupMessageEvent)
                and self._mention_restricts_command(bot_id, event)
            ):
                logger.debug(f"/ab 定向给被 @ 的目标, {bot_id} 跳过 (group={event.group_id})")
                return
            response = await self._persona_ab.command(bot_id, event, ab_text.split()[1:])
            await self._send_reply(bot_id, event, response)
            return

        # ── 私聊自动回复过滤: 命中即静默丢弃(不回复/不写上下文/不入库/不走插件) ──
        # 归档已在 handle_event Step 1 落盘(history 保留)。
        if isinstance(event, PrivateMessageEvent) and self._ignore_auto_reply_enabled():
            if self._is_auto_reply(bot_id, event):
                logger.info(
                    f"Ignoring auto-reply private message: bot={bot_id}, user={event.user_id}, "
                    f"text='{text_preview[:40]}'"
                )
                return

        # ── 群消息: 记录群内 bot 存在(全局指令去重依据) ──
        if isinstance(event, GroupMessageEvent):
            if self._ws and self._ws._bot_manager:
                self._ws._bot_manager.note_group_message(bot_id, event.group_id)
            # 群聊最近消息缓冲(回复时临时注入, 不写入 context)
            await self._note_group_recent(bot_id, event)

        # ── 环境感知: 每次消息刷新缓存(时间/节假日/农历/节气/群聊环境) ──
        # 供 LLM 回复请求注入, 不写入 context
        if not ban_command and self._plugins is not None:
            try:
                chat_type = self._get_chat_type(event)
                chat_id = self._get_chat_id(event)
                perception = await self._plugins.collect_perception(bot_id, event, raw)
                if perception:
                    self._perception_text[(bot_id, chat_type, chat_id)] = perception
            except Exception as e:
                logger.debug(f"Collect perception failed: {e}")

        # ── 群聊多 bot 合并回复指令: 群内多 bot 时只由随机选中的一个 bot 发合并转发 ──
        # (节点发送者署名为各 bot, 内容为各 bot 对该指令的回复, 避免逐条刷屏)
        if not ban_command and isinstance(event, GroupMessageEvent):
            try:
                if await self._try_merged_group_reply(bot_id, event, raw):
                    return
            except Exception as e:
                logger.warning(f"合并回复处理失败: {e}")

        # ── 插件观察钩子: 所有消息(含未 @bot 的群消息)先过一遍插件 ──
        # (活跃记录 / 求婚"同意/拒绝"回复 / 无前缀关键词触发)。
        # 插件明确消费时发送回复并结束; 否则继续正常流程。
        # @ 定向: 点名叫了别的 bot 时, 观察钩子仍运行(保留活跃记录等副作用),
        # 但它的"消费"结果不生效 —— 不由本 bot 回复, 继续交由 gate 判定。
        if not ban_command and self._plugins is not None:
            try:
                mention_restricted = (
                    isinstance(event, GroupMessageEvent)
                    and self._mention_restricts_command(bot_id, event)
                )
                observed_handled, observed_reply = await self._plugins.dispatch_observed(
                    bot_id, event, raw, allow_no_prefix=not mention_restricted,
                )
                if observed_handled:
                    if mention_restricted:
                        logger.debug(
                            f"观察钩子消费被忽略: 指令定向给被 @ 的 bot, {bot_id} "
                            f"(group={event.group_id})"
                        )
                    else:
                        if observed_reply:
                            await self._send_reply(bot_id, event, observed_reply)
                        return
            except Exception as e:
                logger.exception(f"Plugin observe dispatch error: {e}")

        # ── Group gate: only respond if @mentioned, replied-to, or command ──
        if isinstance(event, GroupMessageEvent):
            if not ban_command and not await self._should_respond_to_group(bot_id, event):
                logger.debug(f"Skipping group message (not mentioned): user={event.user_id}")
                return
            # ── @ 定向: 消息里 @ 了具体 bot 时, 指令只由被 @ 的 bot 执行 ──
            # (@ 多只则它们各自执行; 未被 @ 的 bot 静默跳过, 不再参与抽签)
            if self._mention_restricts_command(bot_id, event):
                logger.debug(
                    f"指令定向给被 @ 的 bot, {bot_id} 跳过 (group={event.group_id})"
                )
                return
            # ── 全局指令去重: 群内多 bot 时只由随机选中的一个 bot 回复 ──
            # (如 /占卜 /help; 插件可通过类属性 global_triggers 声明)
            if self._should_defer_global_command(bot_id, event):
                return

        # ── Private chat image rate-limiting ──
        if not ban_command and isinstance(event, PrivateMessageEvent):
            if await self._check_image_rate_limit(bot_id, event, raw):
                # Strip images from the message so LLM only sees text
                event.message = [
                    seg for seg in message_segments(event.message) if seg["type"] != "image"
                ]

        # ── 图片引用归一化: NapCat 群聊图片常只有 file 文件名/路径而无 url,
        # 通过 OneBot get_image API 换取 base64 → data URI(视觉描述/多模态可用)
        # 封禁命令无需取图; 多 bot 去重必须已完成, 才能进入原拦截链执行。
        if not ban_command:
            await self._normalize_image_segments(bot_id, event)

        # ── Run interceptor chain (保持注册顺序, 不前移整条链) ──
        for interceptor in self._interceptors:
            if interceptor is ban_interceptor:
                handled, response = await interceptor.intercept(
                    bot_id, event, raw, check_ban=False,
                )
            else:
                handled, response = await interceptor.intercept(bot_id, event, raw)
            if handled:
                if response:
                    await self._send_reply(bot_id, event, response)
                return

        # ── LLM 排除群(插件同步策略): 命中则不做 LLM 聊天回复, ping 也静默 ──
        # (位于拦截器链之后: 插件命令/内置命令/封禁已正常处理完, 只拦 LLM 链路;
        # 插件每次读取最新 plugin_config, 保存配置后无需重启/重载)
        if isinstance(event, GroupMessageEvent) and self._group_llm_excluded(event.group_id):
            logger.info(f"LLM excluded group {event.group_id}: skip LLM reply (bot={bot_id})")
            return

        # ── ping/PONG: 去除首尾空白后完全匹配(忽略大小写), 群聊不 @ 也回复 ──
        # (群 gate 已放行 ping; 被 ban 用户已被前段 precheck 过滤)
        if self._is_ping_text(event):
            await self._send_reply(bot_id, event, "PONG")
            return

        # ── LLM path ──
        chat_type = self._get_chat_type(event)
        chat_id = self._get_chat_id(event)
        session = None
        reply_options = None
        persona_service = getattr(self, "_persona_service", None)
        if persona_service is not None:
            from copy import deepcopy
            session = await self._ctx_mgr.capture_session(bot_id, chat_type, chat_id)
            bot_config = deepcopy(self._bot_config(bot_id))
            persona = persona_service.resolve(bot_config, session.get("persona_id", ""))
            reply_options = {
                "bot_config": bot_config,
                "persona_content": persona["content"],
            }

        # ── Legacy path: streaming with reply-quote ──
        # Load session context (+ 群聊最近消息临时注入, 不写回 context 文件)
        # 引用消息解析: 用户引用了前一条消息时, 把被引用内容取出来(发送者 +
        # 文本/图片概要), 当轮以 system 块注入 LLM, 并并入该条 user 消息持久化。
        quote_display = ""
        if self._ws is not None:
            try:
                quote_display = await self._resolve_quoted_display(bot_id, event)
            except Exception as e:
                logger.debug(f"引用消息解析失败: {e}")
                quote_display = ""
        context = await self._build_legacy_context(
            bot_id, chat_type, chat_id, event, session=session,
        )
        if quote_display:
            context.append({
                "role": "system",
                "content": f"【引用消息】\n{quote_display}",
            })

        ab_record = None
        ab_service = getattr(self, "_persona_ab", None)
        if ab_service is not None and session is not None:
            ab_record = await ab_service.reserve(bot_id, event, session, persona)
        # Stream behavior is untouched for non-evaluation turns.
        if ab_record is not None:
            full_reply = await ab_service.run(ab_record, event, context, bot_config, self._ws)
        elif reply_options is None:
            full_reply = await self._stream_llm_reply(bot_id, event, context, raw)
        else:
            full_reply = await self._stream_llm_reply(
                bot_id, event, context, raw, reply_options=reply_options,
            )

        # LLM 诊断(未配置/调用失败/空响应)已经展示给用户, 但它不是助手回复:
        # 不写 contexts/ 工作记忆、不落 conversations 表、不触发情感分析。
        # 标记随返回值传递(而非按会话记共享状态): 同一会话的并发消息互不串扰。
        if isinstance(full_reply, LLMDiagnostic):
            logger.warning(
                f"LLM 未产出有效回复(bot={bot_id} {chat_type}:{chat_id}), 本轮不写入上下文与数据库"
            )
            return

        # Save context after streaming completes
        if full_reply.strip():
            user_content = await self._build_user_store_content(
                bot_id, event, quote_display,
            )
            user_msg = {
                # Role = "QQ号-昵称" so the LLM knows WHO said it
                "role": self._speaker_role(event),
                "content": user_content,
                "timestamp": event.time,
            }
            ai_msg = {
                "role": "assistant",
                "content": full_reply,
                "timestamp": int(time_module.time()),
            }
            async with self._context_compaction_scope():
                async with self._database_persistence_scope():
                    if session is not None:
                        written = await self._ctx_mgr.append_context(
                            bot_id, chat_type, chat_id, [user_msg, ai_msg],
                            validated_session=session,
                        )
                    else:
                        written = await self._ctx_mgr.append_context(
                            bot_id, chat_type, chat_id, [user_msg, ai_msg],
                        )
                    if ab_record is not None:
                        await ab_service.note_context(ab_record, written is not False)
                    if written is False:
                        return  # Deleted/replaced generation must not leak into DB or emotion.
                    # history → 数据库 (SQLite)
                    await self._persist_legacy_turn(
                        bot_id, chat_type, chat_id, event,
                        user_msg["content"], full_reply,
                    )
            # 情感系统: 后台分析本轮对话(不阻塞, 失败不影响回复)
            if self._emotion is not None:
                try:
                    self._emotion.schedule_turn(
                        bot_id, event, user_msg["content"], full_reply,
                    )
                except Exception as e:
                    logger.debug(f"情感分析调度失败: {e}")

    # ── 消息内容渲染(上下文存储 / 引用消息 / 图片概要) ──────────

    # 非文本段的占位符(无 summary 时的兜底显示)
    _SEG_PLACEHOLDERS = {
        "image": "[图片]",
        "record": "[语音]",
        "video": "[视频]",
        "face": "[表情]",
        "forward": "[合并转发]",
        "json": "[卡片消息]",
        "file": "[文件]",
    }

    @staticmethod
    def _normalize_seg_summary(summary: str) -> str:
        """规整 NapCat 给非文本段的 summary(如 "[动画表情]"): 未带 [] 时补上。"""
        s = (summary or "").strip()
        if not s:
            return ""
        return s if s.startswith("[") else f"[{s}]"

    async def _render_message_content(
        self, bot_id: str, message, *, describe_missing: bool = False,
    ) -> str:
        """把消息段渲染成给 LLM/上下文看的文本。

        - 纯文本: 原文
        - 文本 + 非文本段: 文本 + 段显示标记(空格连接)
        - 图片段: summary(NapCat 表情包/动画表情等, 如 "[动画表情]")直接用;
          无 summary 的照片 → 有缓存描述则 "[图片]（概要：…）", 否则 "[图片]"。
          describe_missing=True(引用消息场景)时缓存未命中会下载+现调视觉识别;
          False(上下文存储)只读缓存, 当轮已识别才带概要。
        - 无文本时只保留有意义的非文本段: 绝不把段列表的 repr(含归一化后的
          base64 data URI)存进上下文或送进 LLM。
        """
        segs = message_segments(message)

        text = ""
        markers: list[str] = []
        first_photo: dict | None = None  # 需要识别概要的第一张照片(其余照片只留占位)
        first_photo_marker_index: int | None = None
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            data = seg.get("data") or {}
            if stype == "text":
                text += str(data.get("text", "") or "")
                continue
            if stype in ("reply", "at"):
                continue  # 引用段只用于取 id, 不进入内容; @ 不入内容
            if stype == "image":
                summary = self._normalize_seg_summary(
                    str(data.get("summary", "") or "")
                )
                if summary:
                    markers.append(summary)
                else:
                    markers.append("[图片]")
                    if first_photo is None:
                        first_photo = seg
                        first_photo_marker_index = len(markers) - 1
                continue
            markers.append(self._SEG_PLACEHOLDERS.get(stype, "[消息]"))

        if first_photo is not None:
            desc = await self._describe_seg_image(
                bot_id, first_photo, describe_missing=describe_missing,
            )
            if desc:
                # 只替换被描述的第一张照片对应的 marker。
                if first_photo_marker_index is not None:
                    markers[first_photo_marker_index] = f"[图片]（概要：{desc}）"

        body = " ".join(m for m in markers if m)
        if text or body:
            return (text + (" " + body if body else "")).strip()
        # 仅 reply/at 段或空消息: 无内容可表示, 返回空(不存占位噪音)
        return ""

    async def _describe_seg_image(
        self, bot_id: str, seg: dict, *, describe_missing: bool = False,
    ) -> str:
        """识别图片段内容(仅照片, 非 summary 表情图)。

        先取可用引用(url / data URI, 仅文件名时经 get_image 换取)。
        describe_missing=True: 缓存未命中会下载 + 现调视觉(引用消息场景);
        False: 只读缓存, 未命中返回 ""(照片"当轮已识别"才带概要)。
        失败返回 ""。
        """
        from mohobot.utils.cq_code import extract_image_urls

        ref = ""
        try:
            urls = extract_image_urls([seg])
            if urls:
                ref = urls[0]
        except Exception:
            pass
        if not ref:
            file_ref = str((seg.get("data") or {}).get("file", "") or "")
            if file_ref and not file_ref.startswith("base64://"):
                if describe_missing:
                    try:
                        ref = await self._resolve_image_data_uri(bot_id, file_ref)
                    except Exception:
                        ref = ""
                # 非 describe_missing 且无 url: 不可用(不现调)
        if not ref or self._image_cache is None:
            return ""
        try:
            if describe_missing:
                _, desc = await asyncio.wait_for(
                    self._image_cache.get_or_describe(
                        ref, vision_callback=self._vision_callback(bot_id),
                    ),
                    timeout=15.0,
                )
            else:
                desc = await self._image_cache.peek_description(ref) or ""
        except Exception:
            desc = ""
        desc = str(desc or "").strip()
        if desc in ("[图片]", "[图片下载失败]"):
            return ""
        return desc

    # ── 引用消息内容解析(用户引用前一条消息) ────────────────────

    # 引用消息解析缓存: {(bot_id, chat_type, chat_id, message_id): (过期时间, 展示文本 | None)}
    # None 为负缓存(get_msg 查不到时短缓存, 防同一 id 反复打接口)
    # issue #125: OneBot 的 message_id 只在一个账号/会话内唯一, 不同 bot 或
    # 不同群的同号消息并不相同, 必须带上账号与会话维度, 否则 TTL 内会串内容。
    # (实例属性, 在 __init__ 初始化; 类属性会让多实例/测试间相互污染)
    _QUOTE_CACHE_TTL = 600.0    # 解析成功缓存 10 分钟
    _QUOTE_FAIL_TTL = 60.0      # 解析失败缓存 60 秒
    _QUOTE_CACHE_MAX = 500
    _QUOTE_MAX_LEN = 500        # 引用内容展示上限(防 prompt 膨胀)
    # 单回合分段总量熔断: 正常回复只有个位数段, LLM 偶发退化为复读输出时
    # 一次生成可产生数千段, 全部入队会以限速节奏连续刷屏数小时;
    # 超限后剩余分段截断不再发送, 只在日志里标注截断数。
    _MAX_SEGMENTS_PER_TURN = 20

    def _extract_reply_id(self, event: MessageEvent) -> str:
        """取消息里引用(reply)段的消息 id(无/非法返回 "")。"""
        return extract_reply_id(getattr(event, "message", None))

    def _group_message_fingerprint(self, event: MessageEvent) -> str:
        """跨账号稳定的群消息指纹(全局指令/合并回复去重, issue #127)。

        同一条物理消息会经每个 bot 的连接各推送一次, 各账号看到的
        message_id 互不相同, 但发送者、时间、消息内容一致。用这三者构造
        稳定指纹作为抽签/认领 key, 保证同一条消息只被一个 bot 认领。
        """
        from mohobot.history_dedup import group_message_fingerprint
        return group_message_fingerprint(event)

    def _cache_quote(
        self, bot_id: str, chat_type: str, chat_id: str, reply_id: str,
        display: str | None, *, fail: bool = False,
    ) -> None:
        ttl = self._QUOTE_FAIL_TTL if fail else self._QUOTE_CACHE_TTL
        key = (str(bot_id), str(chat_type), str(chat_id), str(reply_id))
        self._quote_cache[key] = (time_module.time() + ttl, display)

    def _prune_quote_cache(self) -> None:
        """清理过期引用缓存; 超上限时按到期先后丢弃最旧条目。"""
        now = time_module.time()
        stale = [k for k, (exp, _) in self._quote_cache.items() if exp <= now]
        for k in stale:
            del self._quote_cache[k]
        if len(self._quote_cache) > self._QUOTE_CACHE_MAX:
            ordered = sorted(
                self._quote_cache, key=lambda k: self._quote_cache[k][0],
            )
            for k in ordered[: len(self._quote_cache) - self._QUOTE_CACHE_MAX]:
                del self._quote_cache[k]

    async def _resolve_quoted_display(self, bot_id: str, event: MessageEvent) -> str:
        """解析被引用消息 → 展示文本(发送者 + 文本/图片概要), 失败返回 ""。

        走 OneBot get_msg 接口(与 relationship 插件一致, NapCat 支持);
        带 TTL 缓存。引用图片时识别概要(describe_missing=True, 未命中现调视觉)。
        """
        reply_id = self._extract_reply_id(event)
        if not reply_id:
            return ""
        chat_type = self._get_chat_type(event)
        chat_id = self._get_chat_id(event)
        cache_key = (str(bot_id), chat_type, chat_id, reply_id)
        self._prune_quote_cache()
        cached = self._quote_cache.get(cache_key)
        if cached is not None:
            return cached[1] or ""
        ws = self._ws
        if ws is None:
            return ""

        resp = None
        try:
            resp = await ws.send_to_bot(
                bot_id, "get_msg", {"message_id": int(reply_id)},
                wait_response=True, timeout=5.0,
            )
        except Exception as e:
            logger.debug(f"get_msg 解析引用消息失败({reply_id}): {e}")
        data = None
        if isinstance(resp, dict):
            status = str(resp.get("status", "") or "").lower()
            try:
                retcode = int(resp.get("retcode", 0) or 0)
            except (TypeError, ValueError):
                retcode = 0
            if status in ("", "ok") and retcode == 0:
                data = resp.get("data")
        if not isinstance(data, dict) or not data.get("message"):
            self._cache_quote(bot_id, chat_type, chat_id, reply_id, None, fail=True)
            return ""

        sender = data.get("sender") or {}
        uid = sender.get("user_id") or reply_id
        name = str(sender.get("card") or sender.get("nickname") or "").strip()
        if uid:
            try:
                name = await ws.get_nickname(bot_id, int(uid), getattr(event, "group_id", None)) or name
            except Exception:
                pass
            if not name:
                name = str(uid)
        try:
            content = await self._render_message_content(
                bot_id, data.get("message"), describe_missing=True,
            )
        except Exception as e:
            logger.debug(f"引用消息内容渲染失败({reply_id}): {e}")
            content = ""
        content = (content or "").strip()
        if not content:
            self._cache_quote(bot_id, chat_type, chat_id, reply_id, None, fail=True)
            return ""
        if len(content) > self._QUOTE_MAX_LEN:
            content = content[: self._QUOTE_MAX_LEN] + "…"
        if name and name != str(uid):
            display = f"{name}({uid}): {content}"
        else:
            display = f"{uid}: {content}"
        self._cache_quote(bot_id, chat_type, chat_id, reply_id, display)
        return display

    async def _build_user_store_content(
        self, bot_id: str, event: MessageEvent, quote_display: str,
    ) -> str:
        """构建该条 user 消息的持久化内容(写 context 文件/数据库)。

        自身消息经 _render_message_content(图片存 summary/概要占位而非段列表);
        有已解析的引用消息时, 引用内容以「【引用消息】」块并入本条消息,
        后续轮次也能追溯用户当时引用了什么。
        """
        own = await self._render_message_content(
            bot_id, getattr(event, "message", ""), describe_missing=False,
        )
        from mohobot.utils.cq_code import (
            empty_message_placeholder, has_meaningful_text, symbol_only_placeholder,
        )
        chat_type = "group" if isinstance(event, GroupMessageEvent) else "private"
        if not has_meaningful_text(own):
            # 空白/纯符号消息: 以标注代替, 否则下一轮重放历史时会再次触发
            # 网关的"内容为空或只有空白/标点"拒绝。
            if own.strip():
                own = symbol_only_placeholder(chat_type, own)
            else:
                own = empty_message_placeholder(chat_type, getattr(event, "message", ""))
        if not quote_display:
            return own
        if own:
            return f"【引用消息】\n{quote_display}\n\n{own}"
        return f"【引用消息】\n{quote_display}"

    async def _resolve_image_data_uri(self, bot_id: str, file_ref: str) -> str:
        """file 文件名/路径 → OneBot get_image → data URI(失败返回 "")。

        NapCat 群聊图片的 image 段常只有 file 字段而没有可下载 url,
        需调用 get_image API 换取 base64(按魔数推断 mime)。
        """
        if not file_ref or file_ref.startswith("base64://"):
            return ""
        ws = self._ws
        if ws is None:
            return ""
        try:
            resp = await ws.send_to_bot(
                bot_id, "get_image", {"file": file_ref},
                wait_response=True, timeout=8.0,
            )
            b64 = str(((resp or {}).get("data") or {}).get("base64", "") or "")
            if b64:
                import base64 as _b64
                mime = "image/jpeg"
                try:
                    head = _b64.b64decode(b64[:64])
                    if head[:4] == b"\x89PNG":
                        mime = "image/png"
                    elif head[:3] == b"GIF":
                        mime = "image/gif"
                    elif head[:2] == b"BM":
                        mime = "image/bmp"
                    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                        mime = "image/webp"
                except Exception:
                    pass
                return f"data:{mime};base64,{b64}"
        except Exception as e:
            logger.debug(f"get_image 失败({file_ref[:40]}): {e}")
        return ""

    # 每条消息最多为前 N 张缺 url 的图片调 get_image(见 _normalize_image_segments)
    _IMAGE_NORMALIZE_MAX = 4

    async def _normalize_image_segments(self, bot_id: str, event: MessageEvent) -> None:
        """把无 url 的图片段(file 为文件名/路径)通过 OneBot get_image 换成 data URI。

        NapCat 群聊图片的 image 段常只有 file 字段(文件名或 file:// 路径)而没有
        可下载的 url, 视觉描述/多模态直接取不到图。这里调用 get_image API
        换取 base64 并写入 data["url"], 下游统一走 data URI。
        失败时保持原样(调用方降级为 "[图片]")。
        """
        event.message = message_segments(event.message)
        # 上限: 每条消息最多为前 N 张缺 url 的图片调 get_image(与视觉描述
        # "只取第一张照片"的口径对齐)。恶意/异常消息塞几十个图片段时,
        # 不至于把事件 task 占在串行 API 调用上(单次超时 8s)。
        attempts = 0
        for seg in event.message:
            if attempts >= self._IMAGE_NORMALIZE_MAX:
                break
            if not (isinstance(seg, dict) and seg.get("type") == "image"):
                continue
            data = seg.setdefault("data", {})
            if str(data.get("url", "") or "").strip():
                continue  # 已有 url
            file_ref = str(data.get("file", "") or "")
            if not file_ref or file_ref.startswith("base64://"):
                continue
            attempts += 1
            uri = await self._resolve_image_data_uri(bot_id, file_ref)
            if uri:
                data["url"] = uri
                logger.debug(f"图片 get_image 成功: {file_ref[:40]} → data URI")
        if attempts >= self._IMAGE_NORMALIZE_MAX:
            logger.debug(f"图片归一化达到上限({self._IMAGE_NORMALIZE_MAX}), 其余段保持原样")

    def _vision_callback(self, bot_id: str):
        """视觉描述回调(供 ImageCache 使用): 本地文件 base64 内嵌, 30s 超时。

        传 bot 配置, 使 bot 级 `vision_provider_override` 生效(多提供商)。
        """
        bot_config = None
        try:
            bot_config = self._bot_config(bot_id)
        except Exception:  # noqa: BLE001
            bot_config = None

        async def _cb(image_url: str, local_path: str) -> str:
            try:
                return await asyncio.wait_for(
                    self._llm.describe_image_file(local_path, bot_config=bot_config),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                logger.warning(f"Vision describe timeout for bot {bot_id}")
                return ""
            except Exception as e:
                logger.warning(f"Vision describe failed for bot {bot_id}: {e}")
                return ""
        return _cb

    # ── ping/PONG ──────────────────────────────────────────────

    @staticmethod
    def _is_ping_text(event) -> bool:
        """去除首尾空白后完全匹配 ping(忽略大小写)。"""
        return extract_plain_text(event.message).lower() == "ping"

    # ── 群聊最近消息(内存缓冲, 回复时临时注入) ─────────────────

    async def _note_group_recent(self, bot_id: str, event: GroupMessageEvent) -> None:
        """把一条群消息记入最近消息缓冲(仅内存, 满 N 条淘汰最旧)。

        图片消息标记 image=True 并记录引用(url/file), 注入时只对最新一张
        调 VLM 识别(走全局缓存), 旧图显示 "[图片]" 占位。
        """
        if self._group_recent_count <= 0:
            return
        try:
            from mohobot.utils.cq_code import extract_image_urls, extract_plain_text
            text = (extract_plain_text(event.message) or "").strip()
            sender = getattr(event, "sender", None)
            name = ""
            if sender is not None:
                name = (getattr(sender, "card", "") or getattr(sender, "nickname", "") or "").strip()
            entry: dict = {
                "user_id": str(event.user_id),
                "name": name or str(event.user_id),
                "content": text[:80],  # 单条截断, 防注入过长
                "time": int(event.time or 0),
            }
            # 图片引用: 优先 url/data URI; 未归一化时兜底 file(识别时再 get_image)
            image_urls = extract_image_urls(event.message)
            if image_urls:
                entry["image"] = True
                entry["image_ref"] = image_urls[0]
            else:
                for seg in message_segments(event.message):
                    if isinstance(seg, dict) and seg.get("type") == "image":
                        file_ref = str((seg.get("data") or {}).get("file", "") or "")
                        if file_ref and not file_ref.startswith("base64://"):
                            entry["image"] = True
                            entry["image_ref"] = ""
                            entry["image_file"] = file_ref
                        break
            key = f"{bot_id}:{event.group_id}"
            buf = self._group_recent_msgs.setdefault(key, [])
            buf.append(entry)
            if len(buf) > self._group_recent_count:
                del buf[:len(buf) - self._group_recent_count]
        except Exception as e:
            logger.debug(f"Note group recent message failed: {e}")

    async def _describe_recent_image(self, bot_id: str, entry: dict) -> str:
        """识别群聊临时上下文中的一张图片(走全局 ImageCache 缓存)。"""
        ref = entry.get("image_ref") or ""
        if not ref and entry.get("image_file"):
            ref = await self._resolve_image_data_uri(bot_id, entry["image_file"])
        if not ref or self._image_cache is None or self._llm is None:
            return ""
        try:
            _, desc = await self._image_cache.get_or_describe(
                ref, vision_callback=self._vision_callback(bot_id),
            )
            return desc if desc and desc != "[图片]" else ""
        except Exception as e:
            logger.debug(f"Describe recent image failed: {e}")
            return ""

    async def _format_group_recent(self, bot_id: str, group_id) -> str:
        """把缓冲中的最近群消息格式化为 prompt 文本段(空则返回 "")。

        图片消息: 只对最新一张调 VLM 识别(走缓存), 其他标 "[图片]" 占位。
        """
        if self._group_recent_count <= 0:
            return ""
        buf = self._group_recent_msgs.get(f"{bot_id}:{group_id}", [])
        if not buf:
            return ""
        # 最新一张图片的索引(从后往前找)
        latest_img_idx = None
        for i in range(len(buf) - 1, -1, -1):
            if buf[i].get("image"):
                latest_img_idx = i
                break
        desc = ""
        if latest_img_idx is not None:
            desc = await self._describe_recent_image(bot_id, buf[latest_img_idx])
        from mohobot.utils.time_utils import TZ_UTC8
        from datetime import datetime as _dt
        lines = []
        for i, entry in enumerate(buf):
            t = ""
            if entry.get("time"):
                try:
                    t = _dt.fromtimestamp(entry["time"], TZ_UTC8).strftime("%H:%M")
                except Exception:
                    t = ""
            content = entry.get("content", "")
            if entry.get("image"):
                if i == latest_img_idx and desc:
                    content = f"{content} [图片]（{desc}）" if content else f"[图片]（{desc}）"
                else:
                    content = f"{content} [图片]" if content else "[图片]"
            lines.append(f"{t} {entry['name']}: {content}")
        return "【群聊最近消息】\n" + "\n".join(lines)

    async def _build_legacy_context(
        self, bot_id: str, chat_type: str, chat_id: str, event=None, *, session=None,
    ) -> list[dict]:
        """加载会话上下文, 临时附加群聊最近消息、环境感知和情感状态。

        临时条目不写回 context 文件, 不参与上下文压缩总结。
        感知与情感使用专用 role, 由 LLMService 并入主系统提示。
        event 供情感系统注入当前用户的好感度/态度块。
        """
        # issue #137: 复用 capture 阶段已校验的会话快照, 避免再读一次 session_index.json。
        if session is not None:
            context = await self._ctx_mgr.load_context(
                bot_id, chat_type, chat_id, validated_session=session,
            )
        else:
            context = await self._ctx_mgr.load_context(bot_id, chat_type, chat_id)
        context = list(context)
        if chat_type == "group":
            recent = await self._format_group_recent(bot_id, chat_id)
            if recent:
                context.append({"role": "system", "content": recent})
        # 环境感知(仅 LLM 请求, 不写入 context): 特殊 role "perception",
        # 由 llm_service 并入主系统提示, 不作为对话中的独立消息
        # (实测独立 system 条目会被模型当成聊天内容议论)
        perception = self._perception_text.get((bot_id, chat_type, chat_id), "")
        if perception:
            context.append({"role": "perception", "content": perception})
        # 情感系统(仅 LLM 请求, 不写入 context): 对该用户的情感状态 + 语气指导
        if self._emotion is not None and event is not None:
            try:
                emotion_block = await self._emotion.build_context_block(bot_id, event)
                if emotion_block:
                    context.append({"role": "emotion", "content": emotion_block})
            except Exception as e:
                logger.debug(f"情感上下文注入失败: {e}")
        return context

    # ── 工具结果泄漏防御(双保险) ─────────────────────────────

    @staticmethod
    def _sanitize_tool_leak(text) -> str:
        """发送前拦截工具结果泄漏: 整条以 "[工具" 开头 → 丢弃;
        含 "\n[工具调用: " 拼接后缀 → 截断。返回 "" 表示不发送。"""
        if not isinstance(text, str) or not text:
            return text
        if text.startswith("[工具"):
            logger.warning("拦截工具结果泄漏消息(整条丢弃)")
            return ""
        idx = text.find("\n[工具调用: ")
        if idx >= 0:
            logger.warning("截断工具结果泄漏后缀")
            return text[:idx]
        return text

    def _context_compaction_scope(self):
        from contextlib import nullcontext

        manager = getattr(self, "_ctx_mgr", None)
        scope = getattr(type(manager), "defer_compaction", None)
        return scope(manager) if callable(scope) else nullcontext()

    def _database_persistence_scope(self):
        from contextlib import nullcontext

        database = getattr(self, "_db", None)
        # Inspect the type so an unconstrained Mock does not invent a protocol.
        scope = getattr(type(database), "persistence_scope", None)
        return scope(database) if callable(scope) else nullcontext()

    async def _persist_legacy_turn(
        self, bot_id: str, chat_type: str, chat_id: str,
        event: MessageEvent, user_text: str, ai_text: str,
    ) -> None:
        """Legacy 路径下把这一轮对话写入数据库 (history → DB)。

        SQLite 写是同步 SQLAlchemy 调用, 经 asyncio.to_thread 移出 event loop:
        正常 1~2ms 无感, 但 WAL 锁竞争时单次写可阻塞至 busy_timeout(15s),
        不能让整条事件链跟着卡住。
        """
        if self._db is None:
            return
        try:
            user_id = str(event.user_id) if chat_type == "private" else chat_id
            if isinstance(event, GroupMessageEvent):
                speaker_nickname = event.sender.card or event.sender.nickname
            else:
                speaker_nickname = event.sender.nickname
            from mohobot.db.maintenance import settle_database_task

            def write_turn():
                self._db.add_conversation(
                    user_id, bot_id, "user", user_text,
                    msg_type="text", meta_data={"chat_type": chat_type, "chat_id": chat_id},
                    speaker_id=str(event.user_id),
                    speaker_nickname=speaker_nickname or None,
                )
                self._db.add_conversation(
                    user_id, bot_id, "agent", ai_text,
                    msg_type="text", meta_data={"chat_type": chat_type, "chat_id": chat_id},
                )

            async with self._database_persistence_scope():
                await settle_database_task(write_turn)
        except Exception as e:
            logger.debug(f"Persist legacy turn to DB failed: {e}")

    @staticmethod
    def _speaker_role(event: MessageEvent) -> str:
        """Build a speaker role string: \"{qq}-{nickname}\" (e.g. 3831097597-墨染荷韵)."""
        if isinstance(event, GroupMessageEvent):
            nickname = event.sender.card or event.sender.nickname or f"User-{event.user_id}"
        else:
            nickname = event.sender.nickname or f"User-{event.user_id}"
        return f"{event.user_id}-{nickname}"

    def _bot_config(self, bot_id: str):
        """当前 bot 的私有配置(BotConfig), 用于旧版路径的人设/模型覆盖。"""
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
            if instance is not None:
                return instance.config
        return None

    # ── Reply behavior (config-driven) ────────────────────────

    # Strong break punctuation (sentence end). NOTE: single \n is NOT a break —
    # double newline (\n\n) is handled separately in _find_cut as a paragraph break.
    _PUNCT_STRONG = "。！？!?…"
    # Soft break punctuation (clause end)
    _PUNCT_SOFT = "；;，,、"

    # ── 长引文保护(歌词/台词引用) ──────────────────────────────
    # 引号内的内容是完整语段(如歌词), 按标点+长度切分会把一句歌词切碎;
    # 引文长度 ≥ _QUOTE_MIN_LEN 时整体单独成一段。
    _QUOTE_OPEN = "\u201c"    # “
    _QUOTE_CLOSE = "\u201d"   # ”
    _QUOTE_MIN_LEN = 16       # 短引语(如 说"你好呀")不单独成段
    # 引文前文字的合法边界(比普通分段多允许 冒号/破折号, 如 "那就唱副歌吧：")
    _QUOTE_PREFIX_BOUNDARY = "。！？!?…；;，,、：:—\n"

    async def _stream_llm_reply(self, bot_id, event, context, raw, *, reply_options=None) -> str:
        """Generate and send the LLM reply per the configured behavior.

        - stream=True:    逐 token 流式接收
        - stream=False:   一次性等待完整回复
        - segment_reply:  按标点+长度切分为多条消息发送
        - segment_delay:  分段之间的随机延迟区间
        - reply_quote:    首条回复是否引用触发消息
        Returns the display reply text (TTS 标签已剥除, 用于 context save)。
        """
        options = reply_options if reply_options is not None else {"bot_config": self._bot_config(bot_id)}
        if not self._segment_reply:
            # Non-segmented: collect everything, send as ONE message at the end
            return await self._send_single_reply(bot_id, event, context, raw, reply_options=options)

        # Non-streaming path: single blocking call, then segment & send
        if not self._stream:
            reply_text, _ = await self._llm.chat(
                bot_id=bot_id,
                event=event,
                context=context,
                raw_event=raw,
                **options,
            )
            if isinstance(reply_text, LLMDiagnostic):
                # 诊断文案照常告知用户(不朗读、不过滤), 标记原样返回给调用方用于跳过持久化。
                await self._send_full_text(
                    bot_id, event, reply_text, note=" (diagnostic)")
                return reply_text
            full_reply = reply_text or ""
            from mohobot.utils.reply_filter import strip_reply_artifacts
            full_reply, tts_text = strip_reply_artifacts(full_reply)
            # fallback 必须是玩家实际看到的展示文本(逐段经过填充词清理/OOC 治理),
            # 不能用过滤前的 full_reply, 否则被删掉的段也会被概率朗读。
            display_parts: list[str] = []
            outcome: dict = {}
            sent = await self._send_full_text(
                bot_id, event, full_reply, collected=display_parts, outcome=outcome)
            if self._reply_delivery_failed(outcome):
                # issue #128: 发送失败时只把用户真正看到的文本交回调用方,
                # 未被投递的内容不得写入 contexts/DB。
                sent_text = "\n".join(display_parts)
                logger.warning(
                    f"[delivery] 回复部分/全部未发出(bot={bot_id}), "
                    f"已发 {len(display_parts)} 段"
                )
                return sent_text
            # 有展示文本但整条被 OOC 丢弃时不能朗读; 纯 <tts> 标注(没有展示
            # 文本)仍保留原有的“只发语音”行为。
            if sent or not full_reply.strip():
                # 用换行保留段边界: 空串拼接会让英文/无标点分段粘成 "worldHow"。
                self._submit_tts(
                    bot_id, event, tts_text, fallback_text="\n".join(display_parts))
            return full_reply if sent else ""

        from mohobot.utils.reply_filter import ReplyArtifactFilter
        # 产物过滤对所有 bot 生效(非 TTS bot 也要剥 <text>/<tool_call> 等泄漏),
        # 提取的朗读文本仅在 TTS 开启时被 _submit_tts 接受
        artifact_filter = ReplyArtifactFilter()

        buffer = ""
        full_reply = ""
        # 实际发给用户的逐段文本(填充词清理/OOC 丢弃/乱码清理之后), 作为
        # 无标注概率朗读的 fallback; 不能直接用 full_reply(过滤前全文)。
        display_parts: list[str] = []
        first_sent = False
        sent_counter = [0]   # 实际发出的段数; 尝试数由 attempted 单独累计
        delivery: dict = {"failed": False}  # issue #128: 本轮是否出现发送失败
        attempted = 0
        cap_dropped = 0      # 达到分段熔断上限后被截断、未尝试发送的段数
        cap_warned = False   # 首次熔断告警每回合只打一次

        def _drop_for_cap() -> None:
            """已满分段上限: 累计截断数并首次告警; 调用方随后不得发送该段。"""
            nonlocal cap_dropped, cap_warned
            if not cap_warned:
                self._warn_segment_cap(bot_id, event)
                cap_warned = True
            cap_dropped += 1

        def _cap_note() -> str:
            """[reply] 日志的截断备注(在全部发送/丢弃决策之后调用)。"""
            return f" (segment cap: -{cap_dropped})" if cap_dropped else ""

        diagnostic: LLMDiagnostic | None = None
        # Issue #57: 模型可能把"检查约束/编写回复/字数检查"写成无标签正文。
        # 这类块只出现在回复开头且被分段逻辑拆成多气泡直发用户, 因此在流式阶段
        # 一旦识别到开头是自查块, 就停止逐段发送、改为整条累积, 结束时清洗后
        # 单条发出(降级为非流式, 牺牲极少数异常回复的流式体验换取不泄漏)。
        reasoning_suppress = False

        async for chunk, is_final in self._llm.chat_stream(
            bot_id=bot_id,
            event=event,
            context=context,
            raw_event=raw,
            **options,
        ):
            if isinstance(chunk, LLMDiagnostic):
                # 诊断不进回复过滤器(过滤后会退化成普通 str 而丢失标记), 单独记下;
                # 先冲刷此前缓冲的正文, 诊断在最后单独发出。
                diagnostic = chunk
                if buffer.strip():
                    if attempted >= self._MAX_SEGMENTS_PER_TURN:
                        _drop_for_cap()
                    else:
                        attempted += 1
                        first_sent = await self._send_segment_delivery(
                            delivery, bot_id, event, buffer, first_sent,
                            collected=display_parts, sent_counter=sent_counter)
                    buffer = ""
                continue
            if chunk:
                # 标签/产物剥除(防跨 chunk 撕裂), 只把显示文本送入分段缓冲
                chunk = artifact_filter.feed(chunk)
                if chunk:
                    buffer += chunk
                    full_reply += chunk

            if not reasoning_suppress and not first_sent and buffer:
                from mohobot.utils.reply_filter import looks_like_unwrapped_reasoning
                if looks_like_unwrapped_reasoning(buffer):
                    reasoning_suppress = True
                    logger.warning(
                        f"检测到无标签自查/推理块(bot={bot_id}), 该轮降级为单条发送并清洗"
                    )

            if reasoning_suppress:
                # 自查块内容既不逐段发送也不进入分段缓冲, 全部留到流结束统一清洗
                buffer = ""
                continue

            # Flush complete segments from the buffer
            flushed = self._flush_ready_segments(buffer)
            buffer = flushed["rest"]
            for seg in flushed["segments"]:
                if attempted >= self._MAX_SEGMENTS_PER_TURN:
                    # 熔断: 流必须继续消费完, 但剩余分段不再发送
                    _drop_for_cap()
                    continue
                attempted += 1
                first_sent = await self._send_segment_delivery(
                    delivery, bot_id, event, seg, first_sent,
                    collected=display_parts, sent_counter=sent_counter)

            if is_final and buffer.strip():
                # Stream ended with text left in the buffer — 正常情况必须冲刷,
                # 但仍受单回合分段熔断约束(不能绕过 attempted 上限)。
                if attempted >= self._MAX_SEGMENTS_PER_TURN:
                    _drop_for_cap()
                else:
                    attempted += 1
                    first_sent = await self._send_segment_delivery(
                        delivery, bot_id, event, buffer, first_sent,
                        collected=display_parts, sent_counter=sent_counter)
                buffer = ""

        # 流结束: 冲刷被扣留的尾部(半截标签等), 提交 TTS 合成(未开启时 no-op)
        rest, tts_text = artifact_filter.finish()
        full_reply += rest
        if reasoning_suppress:
            # 整条清洗后单条发出; 自查内容不能进 TTS
            from mohobot.utils.reply_filter import strip_unwrapped_reasoning
            cleaned = strip_unwrapped_reasoning(full_reply).strip()
            if cleaned:
                if attempted >= self._MAX_SEGMENTS_PER_TURN:
                    _drop_for_cap()
                else:
                    attempted += 1
                    first_sent = await self._send_segment_delivery(
                        delivery, bot_id, event, cleaned, first_sent,
                        collected=display_parts, sent_counter=sent_counter)
            # 清洗后正文若被 OOC 整段丢弃(first_sent 仍为 False), 标注 TTS
            # 也不能念; 但纯 <tts>(cleaned 为空)仍按原行为只发语音。
            sent_text = "\n".join(display_parts)
            delivery_failed = self._reply_delivery_failed(delivery)
            if delivery_failed:
                logger.warning(
                    f"[delivery] 流式回复部分/全部未发出(bot={bot_id}), "
                    f"已发 {sent_counter[0]} 段"
                )
            elif first_sent or not cleaned:
                self._submit_tts(
                    bot_id, event, tts_text, fallback_text=sent_text)
            logger.debug(
                f"Streamed reply (reasoning-suppressed) done: "
                f"{len(full_reply)} -> {len(cleaned)} chars"
            )
            if diagnostic is not None:
                attempted += 1
                await self._send_segment_delivery(
                    delivery, bot_id, event, diagnostic, first_sent,
                    sent_counter=sent_counter)
                self._log_reply(
                    bot_id, event, segments=sent_counter[0],
                    text=f"{cleaned}\n{diagnostic}" if cleaned else str(diagnostic),
                    note=f" (diagnostic){_cap_note()}", attempted=attempted)
                return diagnostic
            self._log_reply(
                bot_id, event, segments=sent_counter[0],
                text=sent_text if delivery_failed else cleaned,
                note=f" (delivery failed){_cap_note()}" if delivery_failed else _cap_note(),
                attempted=attempted)
            # 治理丢弃不属于投递失败, 但用户未见任何正文时同样不能写回记忆。
            return sent_text if delivery_failed else (cleaned if first_sent else "")
        if rest.strip():
            if attempted >= self._MAX_SEGMENTS_PER_TURN:
                _drop_for_cap()
            else:
                attempted += 1
                first_sent = await self._send_segment_delivery(
                    delivery, bot_id, event, rest, first_sent,
                    collected=display_parts, sent_counter=sent_counter)
        if diagnostic is not None:
            # 生成未正常完成: 诊断照常告知用户; 半截正文与诊断都不朗读、不持久化。
            # buffer 已在收到诊断 chunk 时按顺序冲刷, 这里不能重复发送。
            attempted += 1
            await self._send_segment_delivery(
                delivery, bot_id, event, diagnostic, first_sent, sent_counter=sent_counter)
            logger.debug(f"Streamed reply ended with LLM diagnostic after {sent_counter[0]} segment(s)")
            self._log_reply(
                bot_id, event, segments=sent_counter[0],
                text=f"{full_reply}\n{diagnostic}" if full_reply else str(diagnostic),
                note=f" (diagnostic){_cap_note()}", attempted=attempted)
            return diagnostic
        # 所有展示段都被逐段丢弃(first_sent 保持 False)时用户什么都没看到,
        # 标注/无标注朗读都不能念; 纯 <tts>(full_reply 为空)保留只发语音。
        sent_text = "\n".join(display_parts)
        delivery_failed = self._reply_delivery_failed(delivery)
        if delivery_failed:
            logger.warning(
                f"[delivery] 流式回复部分/全部未发出(bot={bot_id}), "
                f"已发 {sent_counter[0]} 段"
            )
        elif first_sent or not full_reply.strip():
            self._submit_tts(
                bot_id, event, tts_text, fallback_text=sent_text)

        # [reply] 可观测性日志: 现有 debug 行不含 bot/会话/正文, "bot 说了什么"
        # 只能翻 history JSONL; 这条 info 版补 120 字预览(与 [llm]/[tool]/[inject] 对齐)。
        self._log_reply(
            bot_id, event, segments=sent_counter[0],
            text=sent_text if delivery_failed else full_reply,
            note=f" (delivery failed){_cap_note()}" if delivery_failed else _cap_note(),
            attempted=attempted)

        logger.debug(
            f"Streamed reply done: {sent_counter[0]} segment(s), "
            f"total {len(full_reply)} chars"
        )
        # 分段熔断仍保留已开始展示的全文语义; 全部被治理丢弃则没有可保存的轮次。
        return sent_text if delivery_failed else (full_reply if first_sent else "")

    @staticmethod
    def _chat_label(event) -> str:
        """事件 → 日志用会话标识(group:123 / private:456, 无标识返回 '?')。"""
        gid = getattr(event, "group_id", None)
        if gid:
            return f"group:{gid}"
        uid = getattr(event, "user_id", None)
        return f"private:{uid}" if uid else "?"

    def _log_reply(self, bot_id, event, *, segments: int, text: str,
                   note: str = "", attempted: int | None = None) -> None:
        """发送口统一的 [reply] 日志(正文只留 120 字预览, 且用 !r 防伪造日志行)。

        segments 是**实际发出**的条数; attempted 是本轮尝试发送的段数(填充词清空 /
        OOC 丢弃 / strip 为空的分段不会真正发送)。0 < segments < attempted 时补
        ``(partial drop)``; segments == 0 仍由调用方给 ``(dropped)``。
        """
        if attempted is not None and 0 < segments < attempted:
            note += " (partial drop)"
        attempted_part = f" attempted={attempted}" if attempted is not None else ""
        logger.info(
            f"[reply] bot={bot_id} chat={self._chat_label(event)} segments={segments}"
            f"{attempted_part} chars={len(text)} text={text[:120]!r}{note}"
        )

    async def _send_single_reply(self, bot_id, event, context, raw, *, reply_options=None) -> str:
        """Non-segmented path: wait for full reply (streaming or not), send once.

        With stream=True the chunks are still consumed incrementally (so the
        LLM call isn't wasted) but only the final assembled text is sent.
        """
        options = reply_options if reply_options is not None else {"bot_config": self._bot_config(bot_id)}
        full_reply = ""
        diagnostic: LLMDiagnostic | None = None
        async for chunk, _ in self._llm.chat_stream(
            bot_id=bot_id,
            event=event,
            context=context,
            raw_event=raw,
            **options,
        ):
            if isinstance(chunk, LLMDiagnostic):
                diagnostic = chunk
                continue
            if chunk:
                full_reply += chunk

        from mohobot.utils.reply_filter import strip_reply_artifacts
        if diagnostic is not None:
            # 生成未正常完成: 把已收到的正文与诊断一并发出, 不朗读、不持久化。
            display, _ = strip_reply_artifacts(full_reply)
            text = "\n".join(part for part in (display.strip(), diagnostic) if part)
            if self._reply_quote:
                message = [
                    {"type": "reply", "data": {"id": str(event.message_id)}},
                    {"type": "text", "data": {"text": text}},
                ]
            else:
                message = text
            await self._send_message(bot_id, event, message, source="llm")
            self._log_reply(
                bot_id, event, segments=1 if text else 0, text=text,
                note=" (diagnostic)")
            return diagnostic
        full_reply, tts_text = strip_reply_artifacts(full_reply)
        # 非分段路径同样过发送口治理(此前完全绕过填充词清理与 OOC 三防)
        if getattr(self, "_strip_english_fillers", True):
            from mohobot.utils.reply_filter import strip_english_fillers
            full_reply = strip_english_fillers(full_reply)
        guarded, drop_reason = self._apply_ooc_guard(full_reply, event)
        if drop_reason:
            logger.info(f"[ooc-guard] 单条回复丢弃(bot={bot_id}, {drop_reason})")
            # 整条回复被 OOC 丢弃: 文本没发出去, 标注/无标注朗读都不能念,
            # 否则用户听到的是自己从未看到的 content。
            self._log_reply(
                bot_id, event, segments=0, text=full_reply, note=" (dropped)", attempted=1)
            return ""
        full_reply = guarded

        text = full_reply.strip()
        if text:
            if self._reply_quote:
                message = [
                    {"type": "reply", "data": {"id": str(event.message_id)}},
                    {"type": "text", "data": {"text": text}},
                ]
            else:
                message = text
            status = await self._send_message(bot_id, event, message, source="llm")
            if status in ("failed", "blocked"):
                # issue #128: 未发出就不朗读、不写记忆(返回空文本由调用方跳过落库)
                logger.warning(
                    f"[delivery] 单条回复未发出(bot={bot_id}, "
                    f"chat={self._chat_label(event)}, status={status})"
                )
                self._log_reply(
                    bot_id, event, segments=0, text=full_reply,
                    note=" (delivery failed)")
                return ""
        self._submit_tts(bot_id, event, tts_text, fallback_text=full_reply)
        self._log_reply(bot_id, event, segments=1 if text else 0, text=full_reply)
        logger.debug(f"Single reply sent: {len(full_reply)} chars")
        return full_reply

    # ── TTS 语音(LLM 自动朗读) ────────────────────────────────

    def _tts_active(self, bot_id: str) -> bool:
        """该 bot 本轮是否启用 TTS: 服务注入 + 全局开关 + per-bot 开关。"""
        if self._tts is None:
            return False
        tts_cfg = getattr(self._global_config, "tts", None)
        if tts_cfg is None or not tts_cfg.enabled:
            return False
        cfg = self._bot_config(bot_id)
        return bool(cfg and cfg.tts_enabled)

    def _submit_tts(
        self, bot_id: str, event: MessageEvent, tts_text: str,
        fallback_text: str | None = None,
    ) -> None:
        """提交 TTS 合成任务; 队列满丢最新, 失败不影响已发出的文本。

        voice_id 在提交时按 per-bot 配置解析好(BotConfig.tts_voice_id,
        留空用全局默认), 队列 worker 无需再查 bot 配置。

        fallback_text: 回复没有 <tts> 标注时的概率朗读兜底(untagged_tts_prob,
        仅队列未满时抽样, 命中后朗读整条文本); 有标注时忽略该参数。
        该文本必须是**实际逐段发出的展示文本**(填充词清理/OOC 丢弃之后),
        不能传过滤前全文。
        """
        if not self._tts_active(bot_id):
            return
        if tts_text:
            origin = "llm"
        else:
            tts_text = self._maybe_untagged_tts(bot_id, fallback_text)
            if not tts_text:
                return
            origin = "llm-untagged"
        tts_text, drop_reason = self._apply_ooc_guard(tts_text, event)
        if drop_reason:
            logger.info(f"[ooc-guard] 跳过 TTS(bot={bot_id}, {drop_reason})")
            return
        tts_text = tts_text.strip()
        if not tts_text:
            return
        from mohobot.services.tts import TTSJob
        if isinstance(event, GroupMessageEvent):
            chat_type, chat_id = "group", str(event.group_id)
        else:
            chat_type, chat_id = "private", str(event.user_id)
        cfg = self._bot_config(bot_id)
        accepted = self._tts.submit(TTSJob(
            bot_id=bot_id, chat_type=chat_type, chat_id=chat_id,
            text=tts_text, source="llm",
            voice_id=(cfg.tts_voice_id or None) if cfg else None,
        ))
        if accepted:
            logger.info(f"TTS 任务已入队({origin}): {tts_text[:30]!r}")

    def _maybe_untagged_tts(self, bot_id: str, text: str | None) -> str:
        """无标注回复的概率朗读抽样; 关闭/未命中/队列满返回空串。

        untagged_tts_prob(0~1, 0=关闭): 命中则朗读整条展示文本, 后续与
        标注路径同管道(同一队列 + OOC 守卫); 队列满时整轮直接不参与抽样。
        """
        text = (text or "").strip()
        if not text:
            return ""
        tts_cfg = getattr(getattr(self, "_global_config", None), "tts", None)
        try:
            prob = float(getattr(tts_cfg, "untagged_tts_prob", 0.0) or 0.0)
        except (TypeError, ValueError):
            return ""
        # NaN/Inf 防护: WebUI 可传 "nan", 而 random() >= nan 恒为 False 会变成 100% 命中。
        if not math.isfinite(prob) or prob <= 0:
            return ""
        if self._tts.queue_full:
            return ""
        if random.random() >= min(prob, 1.0):
            return ""
        logger.debug(f"无标注回复命中概率朗读(bot={bot_id}, prob={prob})")
        return text

    async def _send_full_text(
        self, bot_id, event, text: str, *, quote: bool = True,
        collected: list[str] | None = None,
        note: str = "",
        outcome: dict | None = None,
    ) -> bool:
        """Segment a complete reply text and send with configured delays.

        OOC 英文漂移按**整条回复**判定: 整条回复正常(含中文解释)时不再逐段
        丢弃, 避免把回复中的英文报错/代码块/URL 引用腰斩; 整条漂移才整体丢弃。

        collected: 可选列表, 逐段追加**实际发出**的文本(填充词清理/OOC 丢弃后),
        供无标注概率朗读使用; 不用过滤前全文。
        outcome: 可选 dict(issue #128), 结束时写入
        ``failed``(是否出现发送失败)、``sent_count``、``sent_text``(实际已发文本)。

        分段数量受 _MAX_SEGMENTS_PER_TURN 熔断: 超限的剩余分段不再发送,
        [reply] 日志以 ``(segment cap: -N)`` 标注截断数。
        """
        from mohobot.utils.cq_code import extract_plain_text
        from mohobot.utils.reply_filter import is_foreign_language_reply
        if not text or not text.strip():
            # 空文本不是"被丢弃"的回复: 不发送、不打 warning、不记 [reply](避免噪声)。
            return False
        trigger = extract_plain_text(getattr(event, "message", None) or [])
        # 整条判定与逐段治理使用同一开关; LLMDiagnostic 不属于模型输出, 不判漂移。
        whole_drift = (
            "" if isinstance(text, LLMDiagnostic) or not getattr(self, "_ooc_guard", True)
            else is_foreign_language_reply(text, trigger)
        )
        if whole_drift:
            logger.info(f"[ooc-guard] 整条回复英文漂移, 整条丢弃(bot={bot_id}, {whole_drift})")
            self._log_reply(
                bot_id, event, segments=0, text=text, note=" (dropped)", attempted=1)
            return False
        first_sent = False
        sent_counter = [0]
        flushed = self._flush_ready_segments(text)
        attempted = 0
        cap_dropped = 0
        delivery: dict = {"failed": False}
        for seg in flushed["segments"]:
            if attempted >= self._MAX_SEGMENTS_PER_TURN:
                if cap_dropped == 0:
                    self._warn_segment_cap(bot_id, event)
                cap_dropped += 1
                continue
            attempted += 1
            first_sent = await self._send_segment_delivery(
                delivery, bot_id, event, seg, first_sent, quote=quote,
                check_foreign=False, collected=collected,
                sent_counter=sent_counter)
        if flushed["rest"].strip():
            if attempted >= self._MAX_SEGMENTS_PER_TURN:
                if cap_dropped == 0:
                    self._warn_segment_cap(bot_id, event)
                cap_dropped += 1
            else:
                attempted += 1
                first_sent = await self._send_segment_delivery(
                    delivery, bot_id, event, flushed["rest"], first_sent, quote=quote,
                    check_foreign=False, collected=collected,
                    sent_counter=sent_counter)
        if cap_dropped:
            note = f"{note} (segment cap: -{cap_dropped})"
        if attempted and not sent_counter[0]:
            logger.warning(f"[ooc-guard] 回复全部被丢弃, 未发送任何内容(bot={bot_id})")
        if self._reply_delivery_failed(delivery):
            note = f"{note} (delivery failed)"
        if outcome is not None:
            outcome["failed"] = bool(delivery.get("failed"))
            # 失败原因(sent 时为空): 调用方/日志据此区分 failed 与 blocked。
            outcome["status"] = str(delivery.get("status") or "")
            outcome["sent_count"] = sent_counter[0]
            outcome["sent_text"] = "\n".join(collected or [])
        self._log_reply(
            bot_id, event, segments=sent_counter[0], text=text, attempted=attempted,
            note=note if first_sent else note + " (dropped)",
        )
        return first_sent

    @staticmethod
    def _reply_delivery_failed(delivery: dict | None) -> bool:
        """一次回复发送过程中是否出现过 failed/blocked 的投递(issue #128)。"""
        return bool(delivery and delivery.get("failed"))

    def _warn_segment_cap(self, bot_id: str, event) -> None:
        """分段熔断首次触发的告警(每回合至多一条); 截断总数只进 [reply] 备注。"""
        logger.warning(
            f"[segment-cap] bot={bot_id} chat={self._chat_label(event)} "
            f"单回合分段达到上限 {self._MAX_SEGMENTS_PER_TURN}, 本轮剩余分段不再发送"
        )

    def _apply_ooc_guard(self, seg: str, event, *, check_foreign: bool = True) -> tuple[str, str]:
        """OOC 三防统一入口: 返回 (清理后文本, 丢弃原因)。

        原因非空 = 该段应丢弃。文本发送口与 TTS 文案共用同一判定, 避免
        「文字被清了、TTS 还在念漂移内容」。LLMDiagnostic 是系统文案(常为
        英文错误提示), 不参与治理。

        范围: 本函数只覆盖经过 MessageHandler 的 LLM 内容路径 ——
        _send_single_reply(单条)、_send_full_text(整条漂移判定直接调用
        is_foreign_language_reply, 分段再走 _send_segment)、_submit_tts、
        send_proactive_reply(主动消息)。以下既有旁路不经过本函数, 属已知缺口,
        不能宣称覆盖全部 LLM 输出: persona_ab.py 的 A/B 候选经
        ws.send_private_msg 直发; proactive_chat engine 在拿不到
        message_handler 时也会 WS 直发兜底。
        """
        if not getattr(self, "_ooc_guard", True) or not isinstance(seg, str) or not seg:
            return seg, ""
        if isinstance(seg, LLMDiagnostic):
            return seg, ""
        from mohobot.utils.cq_code import extract_plain_text
        from mohobot.utils.reply_filter import (
            is_chinese_trigger, is_foreign_language_reply, looks_like_monologue,
            strip_exotic_glyphs,
        )
        from mohobot.utils.cq_code import has_meaningful_text
        seg = strip_exotic_glyphs(seg)
        trigger = ""
        msg = getattr(event, "message", None)
        if msg:
            trigger = extract_plain_text(msg)
        # 清理后只剩标点/空白(如整段外文被删后残留 ".")→ 整段不发
        if not has_meaningful_text(seg):
            return "", "清理后无有效内容"
        # 内心独白只在中文会话里判: 英文会话里 "Wait, ..." 是正常表达。
        if is_chinese_trigger(trigger) and looks_like_monologue(seg):
            return "", f"内心独白: {seg[:40]!r}"
        if check_foreign:
            foreign = is_foreign_language_reply(seg, trigger)
            if foreign:
                return "", f"英文漂移({foreign}): {seg[:40]!r}"
        return seg, ""

    async def _send_segment(self, bot_id, event, seg: str, first_sent: bool, *,
                            quote: bool = True, check_foreign: bool = True,
                            collected: list[str] | None = None,
                            sent_counter: list[int] | None = None,
                            delivery: dict | None = None) -> bool:
        """Send one segmented message, stripped of whitespace.

        quote=False 跳过首条回复引用(主动消息没有真实来消息可引用)。
        collected: 非 None 时追加**实际发出**的清洗后文本(被丢弃的段不追加),
        供无标注概率朗读取“用户真正看到的文本”。
        sent_counter 可选: 只有真正调用 _send_message 之后才 +1, 供调用方区分
        「尝试发送」与「实际发出」(填充词清空/OOC 丢弃/strip 为空都不会发送)。
        delivery 可选(issue #128): 发送返回 failed/blocked 时置
        ``delivery["failed"] = True``, 且不把该段计入 collected/sent_counter
        — 用户没收到的内容不能当成"已经说过"。
        Returns the updated first_sent flag.
        """
        # OOC 治理: 清理中文回复里突兀的英文话语标记(Well,/Okay so,/As an AI…)。
        # 放在发送口统一处理, 流式与非流式都覆盖; 开关见 reply.strip_english_fillers。
        if getattr(self, "_strip_english_fillers", True) and isinstance(seg, str) and seg:
            from mohobot.utils.reply_filter import strip_english_fillers
            cleaned = strip_english_fillers(seg)
            if cleaned != seg:
                seg = cleaned
                if not seg.strip():
                    return first_sent
        # OOC 三防(2026-10 生产样本驱动): 删乱码符号; 丢弃内心独白段; 丢弃中文
        # 会话下整段漂成英文的段。发送口与 TTS 文案共用 _apply_ooc_guard;
        # 开关见 reply.ooc_guard_enabled。
        if getattr(self, "_ooc_guard", True) and isinstance(seg, str) and seg:
            cleaned, drop_reason = self._apply_ooc_guard(
                seg, event, check_foreign=check_foreign)
            if drop_reason:
                logger.info(f"[ooc-guard] 丢弃段(bot={bot_id}, {drop_reason})")
                return first_sent
            seg = cleaned
        seg = seg.strip()
        if not seg:
            return first_sent  # Empty after strip — skip

        was_sent = first_sent
        if first_sent:
            # Random delay between consecutive messages (config-driven)
            await asyncio.sleep(random.uniform(self._seg_delay_min, self._seg_delay_max))
            message: str | list[dict] = seg
        else:
            if quote and self._reply_quote:
                # First segment quotes the user's message
                message = [
                    {"type": "reply", "data": {"id": str(event.message_id)}},
                    {"type": "text", "data": {"text": seg}},
                ]
            else:
                message = seg
            first_sent = True

        status = await self._send_message(bot_id, event, message, source="llm")
        if status in ("failed", "blocked"):
            logger.warning(
                f"[delivery] 回复未发出(bot={bot_id}, chat={self._chat_label(event)}, "
                f"status={status}), 不计入已发送内容"
            )
            if delivery is not None:
                delivery["failed"] = True
                delivery["status"] = status
            # 该段没发出: 返回发送前的状态, 不能把首段失败当成"已发出首条"。
            return was_sent
        if collected is not None:
            collected.append(seg)
        if sent_counter is not None:
            sent_counter[0] += 1
        return first_sent

    async def _send_segment_delivery(
        self, delivery: dict | None, *args, **kwargs,
    ) -> bool:
        """`_send_segment` 的兼容包装: 携带投递结果容器(delivery)。

        既有测试/子类会把实例上的 `_send_segment` 替换成不接受 delivery 的
        旧签名; 只有该关键字不匹配时才回退, 其余 TypeError 照常抛出。
        """
        try:
            return await self._send_segment(*args, delivery=delivery, **kwargs)  # type: ignore[call-arg]
        except TypeError as exc:
            if "unexpected keyword argument 'delivery'" not in str(exc):
                raise
            return await self._send_segment(*args, **kwargs)

    async def send_proactive_reply(self, bot_id: str, event: MessageEvent, text: str) -> str:
        """发送 bot 主动发起的回复, 形态与被动回复一致(分段/段延迟/TTS 跟随同一套配置),
        但不做回复引用(主动消息没有可引用的来消息)。

        issue #131: 主动消息在 LLM 生成完成后、真正发送前必须重新确认 bot 仍启用;
        发送失败(#128)时不返回"已发出"的文本, 避免把用户没收到的内容写回上下文。

        Returns 实际发出的展示文本(TTS 标注已剥除), 供调用方写回上下文; 空文本不发送。
        """
        full_reply = (text or "").strip()
        if not full_reply:
            return ""
        if not self._bot_enabled_for_send(bot_id):
            logger.info(
                f"[proactive] bot={bot_id} 已禁用/离线, 丢弃主动消息 {len(full_reply)} 字符"
            )
            return ""
        from mohobot.utils.reply_filter import strip_reply_artifacts
        full_reply, tts_text = strip_reply_artifacts(full_reply)
        if not full_reply.strip():
            # 纯 TTS 标注无展示文本: 不发文本, 仍提交语音
            self._submit_tts(bot_id, event, tts_text)
            return ""
        if self._segment_reply:
            display_parts: list[str] = []
            outcome: dict = {}
            sent = await self._send_full_text(
                bot_id, event, full_reply, quote=False,
                collected=display_parts, note=" (proactive)", outcome=outcome)
            display_text = "\n".join(display_parts)
            if self._reply_delivery_failed(outcome):
                # 部分/全部投递失败: 只把用户真正看到的文本交回调用方
                if not display_text:
                    return ""
            elif not sent:
                return ""
            # 全部段均发出时保持旧契约(返回完整展示文本); 部分投递时返回实际已发文本
            result_text = display_text if self._reply_delivery_failed(outcome) else full_reply
        else:
            guarded, drop_reason = self._apply_ooc_guard(full_reply, event)
            if drop_reason:
                logger.info(f"[ooc-guard] 主动消息丢弃(bot={bot_id}, {drop_reason})")
                return ""
            status = await self._send_message(bot_id, event, guarded, source="llm")
            if status in ("failed", "blocked"):
                logger.warning(
                    f"[delivery] 主动消息未发出(bot={bot_id}, status={status})"
                )
                return ""
            display_text = guarded
            result_text = guarded
            self._log_reply(
                bot_id, event, segments=1, text=guarded, note=" (proactive)")
        self._submit_tts(bot_id, event, tts_text, fallback_text=display_text)
        return result_text

    def _bot_enabled_for_send(self, bot_id: str) -> bool:
        """发送前确认 bot 仍启用/在线(issue #131)。

        没有 bot_manager 的测试桩/旧环境返回 True, 保持既有行为; 真实运行环境
        以当前实例的 enabled 与 stale 标记为准。禁用中的 bot 出站层也会再次拦截。
        """
        ws = getattr(self, "_ws", None)
        manager = getattr(ws, "_bot_manager", None) if ws is not None else None
        getter = getattr(manager, "get", None) if manager is not None else None
        if not callable(getter):
            return True
        try:
            instance = getter(bot_id)
        except Exception as exc:  # noqa: BLE001 - 状态查询失败时保守不发送
            logger.warning(f"[proactive] 查询 bot {bot_id} 状态失败: {exc}")
            return False
        if instance is None:
            return True  # 交由发送层给出 not_connected 结果
        config = getattr(instance, "config", None)
        if not getattr(config, "enabled", True):
            return False
        return not bool(getattr(instance, "stale", False))

    def _flush_ready_segments(self, buffer: str) -> dict:
        """Split buffered text into ready-to-send segments.

        Rules (标点符号+长度分隔法):
          0. 长引文保护: 引号(“”)内长度 ≥ _QUOTE_MIN_LEN 的引文(歌词/台词)
             整体单独成段, 引文未闭合(流式中途)时绝不在引文中间切分;
             引文前缀仍按 _SEG_MAX_LEN 分段
          1. Double newline (\n\n) — paragraph break, splits without min length;
             empty/whitespace-only pieces are normalized away, not returned as segments
          2. Hard cap: force-flush at _SEG_MAX_LEN, cutting at last punctuation
          3. Segment ≥ _SEG_MIN_LEN may flush at last strong/soft punctuation
        """
        segments: list[str] = []
        n = len(buffer)

        def append_nonblank(segment: str) -> None:
            # Sending strips segment edges; don't make a blank line its own attempted
            # delivery (or consume the per-turn segment cap). Newlines within content
            # and the first paragraph separator stay verbatim; excess blank lines normalize away.
            if segment.strip():
                segments.append(segment)

        # 一次线性扫描收集全部"长引号对"(绝对索引)与首个未闭合引号位;
        # 循环用游标 pos 在原字符串上推进, 不再每轮重扫剩余文本。
        # (旧实现每轮 find + 切片重扫, 引号密集长文本为 O(n²/60):
        #  实测 400KB 单次调用 65s 且同步阻塞 event loop, 见审查 G3。)
        spans, unclosed_at = self._scan_long_quotes(buffer)
        si = 0
        pos = 0
        while True:
            # 0. 长引文保护(优先于其它规则)
            kind = open_idx = close_idx = None
            while si < len(spans) and spans[si][0] < pos:
                si += 1
            if si < len(spans):
                o, c = spans[si]
                if unclosed_at is not None and pos <= unclosed_at < o:
                    kind, open_idx = "unclosed", unclosed_at - pos
                else:
                    kind, open_idx, close_idx = "closed", o - pos, c - pos
            elif unclosed_at is not None and unclosed_at >= pos:
                kind, open_idx = "unclosed", unclosed_at - pos
            if kind is not None and open_idx is not None and open_idx >= 0:
                before = buffer[pos : pos + min(open_idx, self._seg_max_len)]
                cut = self._quote_prefix_cut(before) if before else None
                # Only inspect the bounded prefix, never the protected quote.
                if cut is None and open_idx >= self._seg_max_len:
                    cut = self._find_cut(before) or self._seg_max_len
                if cut:
                    append_nonblank(buffer[pos : pos + cut])
                    pos += cut
                    # For an incomplete quote, keep a short remaining prefix with
                    # the quote until its closing delimiter arrives. Long prefixes
                    # continue flushing so no unprotected segment exceeds the cap.
                    if kind == "unclosed" and open_idx - cut < self._seg_max_len:
                        break
                    continue
                if kind == "unclosed":
                    # Keep the remaining short prefix and incomplete quote until
                    # another boundary or the closing quote arrives.
                    break
                if not before.strip():
                    append_nonblank(buffer[pos + open_idx : pos + close_idx + 1])
                else:
                    # Preserve the existing attachment of a short, boundary-free
                    # prefix to its complete quote.
                    append_nonblank(buffer[pos : pos + close_idx + 1])
                pos += close_idx + 1
                si += 1
                continue

            # 1. Double newline paragraph break — split regardless of length.
            idx = buffer.find("\n\n", pos)
            if idx != -1:
                paragraph_cut = (idx - pos) + 2
                # Keep the first paragraph separator verbatim, but normalize
                # further consecutive newlines instead of returning blank segments.
                append_nonblank(buffer[pos : pos + paragraph_cut])
                pos += paragraph_cut
                while pos < n and buffer[pos] == "\n":
                    pos += 1
                continue

            # 2. Hard cap reached — cut at last punctuation within cap, else force
            if n - pos >= self._seg_max_len:
                cut = self._find_cut(buffer[pos : pos + self._seg_max_len])
                if cut is None:
                    cut = self._seg_max_len
                append_nonblank(buffer[pos : pos + cut])
                pos += cut
                continue

            # 3. Min length + punctuation break
            if n - pos >= self._seg_min_len:
                cut = self._find_cut(buffer[pos:])
                if cut is not None and cut >= self._seg_min_len:
                    append_nonblank(buffer[pos : pos + cut])
                    pos += cut
                    continue

            break

        return {"segments": segments, "rest": buffer[pos:]}

    def _scan_long_quotes(self, text: str) -> tuple[list[tuple[int, int]], int | None]:
        """一次线性扫描: 收集全部"长引号对"(绝对索引, 按出现序)与首个未闭合引号位。

        语义与原 `_find_long_quote` 的跳步扫描完全一致:
        从第一个 ``“`` 起, 找其后第一个 ``”``; 长度不足则跳过该对(从 ``”`` 后继续),
        长度足够则记为一个 span 并从 ``”`` 后继续; 某个 ``“`` 后再无 ``”`` 即为未闭合。
        返回 (closed spans, unclosed open 位或 None); unclosed 之后的 span 不存在
        (扫描在未闭合处停止), 与逐段调用的旧语义等价。
        """
        spans: list[tuple[int, int]] = []
        o = text.find(self._QUOTE_OPEN)
        while o != -1:
            c = text.find(self._QUOTE_CLOSE, o + 1)
            if c == -1:
                return spans, o
            if c - o - 1 >= self._QUOTE_MIN_LEN:
                spans.append((o, c))
            o = text.find(self._QUOTE_OPEN, c + 1)
        return spans, None

    def _find_long_quote(self, text: str) -> tuple[str, int, int] | None:
        """找第一对长度 ≥ _QUOTE_MIN_LEN 的引号。

        返回 ("closed", 引号起, 引号止) / ("unclosed", 引号起, 占位);
        引号未闭合(流式中途)时即使后面还有成对引号也视为未闭合。
        没有长引文返回 None(短引语走普通分段规则)。

        .. note:: 分段主循环已改用 `_scan_long_quotes`(一次线性扫描 + 游标),
           本方法保留供外部调用/兼容; 两者语义一致。
        """
        open_idx = text.find(self._QUOTE_OPEN)
        while open_idx != -1:
            close_idx = text.find(self._QUOTE_CLOSE, open_idx + 1)
            if close_idx == -1:
                return ("unclosed", open_idx, -1)
            if close_idx - open_idx - 1 >= self._QUOTE_MIN_LEN:
                return ("closed", open_idx, close_idx)
            open_idx = text.find(self._QUOTE_OPEN, close_idx + 1)
        return None

    def _quote_prefix_cut(self, before: str) -> int | None:
        """引文前文字的边界切点(双换行/强标点/冒号/软标点, 取最后一个)。"""
        idx = before.rfind("\n\n")
        if idx != -1:
            return idx + 2
        for i in range(len(before) - 1, -1, -1):
            if before[i] in self._QUOTE_PREFIX_BOUNDARY and before[i] != "\n":
                return i + 1
        return None

    def _find_cut(self, text: str) -> int | None:
        """Find the cut position: last \\n\\n, else last strong, else last soft punct."""
        idx = text.rfind("\n\n")
        if idx != -1 and idx + 2 <= len(text):
            return idx + 2
        for i in range(len(text) - 1, -1, -1):
            if text[i] in self._PUNCT_STRONG:
                return i + 1
        for i in range(len(text) - 1, -1, -1):
            if text[i] in self._PUNCT_SOFT:
                return i + 1
        return None

    async def _handle_notice(self, bot_id: str, event: NoticeEvent, raw: dict) -> None:
        """Handle notice events — dispatch to plugins."""
        # 戳一戳(OneBot: notice_type=notify, sub_type=poke) → 反射通道
        if event.notice_type == "notify" and event.sub_type == "poke":
            await self._handle_poke(bot_id, event)

        logger.debug(f"Notice from bot {bot_id}: {event.notice_type}")
        await self._plugins.dispatch_notice(bot_id, event, raw)

    # 戳一戳内置默认文案(bot 私有 / 全局配置都没有时兜底)
    DEFAULT_TOUCH_REPLIES = [
        "呜哇！吓我一跳～",
        "嘿嘿，别戳啦～",
        "唔……怎么了？",
        "戳我干嘛呀～",
    ]

    async def _handle_poke(self, bot_id: str, event: NoticeEvent) -> None:
        """戳一戳: 确认戳的是本 bot 后,回复固定文案。

        文案优先级: bot 私有 touch_replies > 全局 touch_replies > 内置默认。
        """

        # 判断被戳对象是不是本 bot(target_id 可能缺省)
        bot_qq = bot_id
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
            if instance is not None:
                bot_qq = str(instance.qq)
        target = str(event.target_id or "")
        if target and target not in ("0", "0.0") and target != bot_qq:
            return  # 戳的是别人,忽略

        replies = self._resolve_touch_replies(bot_id)
        if replies and self._ws:
            text = random.choice(replies)
            if event.group_id:
                await self._ws.send_group_msg(bot_id, event.group_id, text)
            else:
                await self._ws.send_private_msg(bot_id, event.user_id, text)

    def _resolve_touch_replies(self, bot_id: str) -> list[str]:
        """解析戳一戳固定回复列表: bot 私有 > 全局配置 > 内置默认。"""
        instance = None
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
        if instance is not None and getattr(instance.config, "touch_replies", []):
            return list(instance.config.touch_replies)
        if self._global_config is not None:
            global_replies = getattr(self._global_config, "touch_replies", None) or []
            if global_replies:
                return list(global_replies)
        return list(self.DEFAULT_TOUCH_REPLIES)

    async def _handle_request(self, bot_id: str, event: RequestEvent, raw: dict) -> None:
        """Handle request events (friend add, group add/invite).

        先交给插件(关系管理器等)处理: 插件 on_request 返回 True 表示已接管
        (自动规则/审批转发)。未接管时**静默不处理** —— 不自动同意也不拒绝,
        申请保留由人工/群管理员处理(bot 作为群管理员不应自动通过用户进群申请)。
        """
        if self._plugins is not None:
            try:
                handled = await self._plugins.dispatch_request(bot_id, event, raw)
                if handled:
                    return
            except Exception as e:
                logger.error(f"Request dispatch failed: {e}")

        # 插件未接管 → 静默跳过(不再自动同意)
        logger.info(
            f"Request 未被插件接管, 静默不处理: bot={bot_id} "
            f"type={event.request_type} user={event.user_id} flag={event.flag}"
        )

    async def _handle_meta(self, bot_id: str, event: MetaEvent, raw: dict) -> None:
        """Handle meta events (heartbeat, lifecycle)."""
        if event.meta_event_type == "heartbeat":
            logger.debug(f"Heartbeat from bot {bot_id}")
        elif event.meta_event_type == "lifecycle":
            logger.info(f"Bot {bot_id} lifecycle: {raw.get('sub_type', 'connect')}")
        await self._plugins.dispatch_meta(bot_id, event, raw)

    async def _send_message(
        self, bot_id: str, event: MessageEvent, message: str | list[dict],
        source: str = "auto",
    ) -> str:
        """Send a message to the appropriate chat (private or group).

        source 写入归档行: "llm"=LLM 生成的回复, "auto"=命令/插件等机械内容。

        Returns 投递状态(sent/failed/blocked/unknown, issue #128): 主链据此
        决定哪些文本可以写入对话记忆, 未确认发出的内容不得当成"已说过"。
        WS 未提供 send_message_with_status(旧桩/fake)时按旧路径发送并返回
        "unknown"(无法确认, 保持既有测试行为)。
        """
        sender = getattr(self._ws, "send_message_with_status", None)
        if callable(sender):
            # ack_timeout=0: 派发即返回, 回执由传输层后台等 echo(≤8s)后归档
            # 真实 message_id; 主链不再逐段阻塞一个默认 5s 的等待窗口
            # (issue #128 review: 慢适配器会把流式回复串成 5s/段)。
            if isinstance(event, PrivateMessageEvent):
                result = await sender(
                    bot_id, "private", event.user_id, message,
                    source=source, ack_timeout=0.0)
            elif isinstance(event, GroupMessageEvent):
                result = await sender(
                    bot_id, "group", event.group_id, message,
                    source=source, ack_timeout=0.0)
            else:
                return "unknown"
            return str(getattr(result, "status", None) or "unknown")
        if isinstance(event, PrivateMessageEvent):
            await self._ws.send_private_msg(bot_id, event.user_id, message, source=source)
        elif isinstance(event, GroupMessageEvent):
            await self._ws.send_group_msg(bot_id, event.group_id, message, source=source)
        return "unknown"

    async def _send_reply(
        self, bot_id: str, event: MessageEvent, reply: str | list[dict]
    ) -> None:
        """Alias for _send_message — send a reply.

        群聊超长纯文本(>300 字符且多行)自动改用合并转发, 避免刷屏;
        合并转发失败(客户端不支持)时回退普通文本发送。
        发送前过工具结果泄漏防御(双保险, 正常链路已不回显工具结果)。
        """
        if isinstance(reply, str):
            reply = self._sanitize_tool_leak(reply)
            if not reply:
                return
        if (
            isinstance(reply, str)
            and isinstance(event, GroupMessageEvent)
            and len(reply) >= self._forward_min_len
        ):
            if await self._try_send_forward(bot_id, event, reply):
                return
        await self._send_message(bot_id, event, reply)

    # 合并转发阈值: 群聊文本回复超过 600 字时改用合并转发
    # (短内容直接发一条; /help 等较长指令式输出自动合并)
    _forward_min_len = 600

    # 框架内置全局指令(/ 前缀, 群内多 bot 只由随机选中的一个 bot 回复)
    _GLOBAL_COMMANDS = {"/help", "/tts", "/persona"}
    # 前缀匹配的全局指令(带参数的命令): 封禁系统 /ban /pass /dec-* 系列
    _GLOBAL_COMMAND_PREFIXES = ("/ban", "/pass", "/dec-")

    # 群聊多 bot 合并回复指令: 各 bot 对这些指令的回复数据相互独立,
    # 多 bot 群里会各答一条造成刷屏 → 只由随机选中的一个 bot 发一条合并转发,
    # 节点署名为各 bot(内容 = 各 bot 的回复)。私聊/单 bot 群不受影响。
    _MERGED_GROUP_TRIGGERS = (
        "赞我", "/赞我", "zanwo", "/zanwo",
        "/好感度", "/关系阶段", "/好感排行", "/负好感排行",
    )

    def _should_defer_global_command(self, bot_id: str, event: GroupMessageEvent) -> bool:
        """全局指令去重: 命中全局指令且群内有多个 bot 时,
        只有随机选中的一个 bot 回复, 其余静默跳过(不回复, 也不交给 LLM)。

        精确匹配(插件 global_triggers + 内置 /help) + 前缀匹配(封禁系统命令)。
        """
        if not (self._ws and self._ws._bot_manager):
            return False
        text = extract_plain_text(event.message).strip()
        if not text:
            return False
        # 命中集合: 内置 + 插件声明的 global_triggers
        triggers = set(self._GLOBAL_COMMANDS)
        if self._plugins is not None:
            for meta in getattr(self._plugins, "_plugins", []):
                inst = meta.get("instance")
                if inst is None:
                    continue
                gt = getattr(inst.__class__, "global_triggers", None)
                if isinstance(gt, (set, list, tuple)):
                    triggers.update(str(t) for t in gt)
        ban_interceptor = self._get_ban_interceptor()
        is_global = (
            text.split(maxsplit=1)[0].lower() in self._GLOBAL_COMMANDS
            or (ban_interceptor is not None and ban_interceptor.is_ban_command(event))
            or text.startswith(self._GLOBAL_COMMAND_PREFIXES)
        )
        if not is_global:
            # 精确匹配 + 命令+空格参数的前缀匹配(如 "/点歌 白鸟" 命中 "/点歌")
            for t in triggers:
                if text == t or text.startswith(t + " "):
                    is_global = True
                    break
        if not is_global:
            return False
        # @ 定向优先于抽签: 被 @ 的 bot 都应执行(可能多只), 未被 @ 的已在
        # gate 阶段跳过, 这里不能再抽签削掉其中一部分。开头 @ 任意具体 QQ
        # (包括其他框架的 bot)同样属于定向，不能落入随机抽签。
        if self._leading_at_targets(event) or self._mentioned_bot_ids(event):
            return False
        # 随机选中的 bot 才回复(同一条消息多 bot 协程共享同一抽签结果)。
        # issue #127: 各账号 message_id 不同, 用跨账号稳定指纹认领, 避免
        # 同一物理消息被多只 bot 同时执行或全部 defer。
        bm = self._ws._bot_manager
        fingerprint = self._group_message_fingerprint(event)
        claim = getattr(bm, "claim_global_command", None)
        if claim is not None:
            chosen = claim(str(event.group_id), fingerprint)
        else:  # 兼容旧 BotManager / 测试替身
            chosen = bm.pick_bot_for_group(str(event.group_id), fingerprint)
        if chosen is None or chosen == bot_id:
            return False
        logger.debug(f"全局指令 {text!r} 由 {chosen} 回复, {bot_id} 跳过")
        return True

    # ── 群聊多 bot 合并回复 ───────────────────────────────────

    @classmethod
    def _match_merged_trigger(cls, text: str) -> str | None:
        """命中合并回复指令则返回命中的触发词(精确 / 命令+空格参数), 否则 None。"""
        for t in cls._MERGED_GROUP_TRIGGERS:
            if text == t or text.startswith(t + " "):
                return t
        return None

    async def _try_merged_group_reply(
        self, bot_id: str, event: GroupMessageEvent, raw: dict
    ) -> bool:
        """群聊多 bot 合并回复: 命中触发词且群内有多 bot 时,
        由随机选中的一个 bot 收集所有 bot 的回复, 以合并转发送出(节点署名各 bot)。

        返回 True 表示消息已被消费(其余 bot 静默跳过, 不再走原流程)。
        """
        if not (self._ws and self._ws._bot_manager):
            return False
        text = extract_plain_text(event.message).strip()
        if not text or self._match_merged_trigger(text) is None:
            return False

        bm = self._ws._bot_manager
        group_id = str(event.group_id)
        bots = bm.bots_in_group(group_id)
        if len(bots) <= 1:
            return False  # 单 bot 群: 走原流程即可
        # @ 定向: 用户点名了具体目标时, 由被 @ 的 bot 各自正常回复
        # (不合并成一条转发, 否则"@ A"却收到包含 A 与 B 的合并消息)。
        # 开头 @ 外部 bot 时也由 gate 拦截，不能让合并回复抢先执行。
        if self._leading_at_targets(event) or self._mentioned_bot_ids(event):
            return False
        sender = bm.pick_bot_for_group(
            group_id, self._group_message_fingerprint(event)) or bots[0]
        if bot_id != sender:
            logger.debug(f"合并回复指令 {text!r} 由 {sender} 发送, {bot_id} 跳过")
            return True

        # 逐 bot 收集回复(每个 bot 以自己的身份执行, 数据/动作互不串);
        # 没有回复的 bot 不进节点, 不用占位(修三条独立回复都只见一条后的
        # "后续 bot 全部静默" 情况下满屏"(无响应)"的问题)
        replies: dict[str, str] = {}
        for b in bots:
            reply = await self._collect_merged_reply(b, event, raw, text)
            if reply:
                replies[b] = reply

        nodes = []
        for b in bots:
            if b not in replies:
                continue
            bot_qq, bot_nick = self._bot_identity(b)
            nodes.append({
                "type": "node",
                "data": {
                    "user_id": str(bot_qq),
                    "nickname": bot_nick,
                    "content": [{"type": "text", "data": {"text": replies[b]}}],
                },
            })

        if not nodes:
            logger.debug(f"合并回复 {text!r}: 所有 bot 均无回复, 静默跳过(群 {group_id})")
            return True

        try:
            await self._ws.send_group_forward_msg(sender, event.group_id, nodes)
            logger.info(
                f"合并回复 {text!r}: {len(nodes)} 个 bot 的回复已合并发送(群 {group_id})"
            )
        except Exception as e:
            # 合并转发发送失败 → 发送者自己的那条普通回复
            logger.warning(f"合并转发发送失败, 退化为普通回复: {e}")
            own = replies.get(sender)
            if own:
                await self._send_reply(sender, event, own)
        return True

    async def _collect_merged_reply(
        self, bot_id: str, event: GroupMessageEvent, raw: dict, text: str
    ) -> str | None:
        """以指定 bot 的身份执行该指令, 返回它会回复的文本(无响应返回 None)。

        依次尝试: 插件 on_message(赞我等) → 插件观察钩子 → 内置命令拦截器。
        各处理器的回复都是"返回文本"而非直接发送, 因此可安全收集。
        """
        try:
            if self._plugins is not None:
                handled, reply = await self._plugins.intercept(bot_id, event, raw)
                if not handled:
                    handled, reply = await self._plugins.dispatch_observed(
                        bot_id, event, raw
                    )
                if handled:
                    return self._reply_to_text(reply)
            if self._command_handler is not None:
                handled, reply = await self._command_handler.intercept(
                    bot_id, event, raw
                )
                if handled:
                    return self._reply_to_text(reply)
        except Exception as e:
            logger.warning(f"合并回复收集失败(bot={bot_id}): {e}")
        return None

    @staticmethod
    def _reply_to_text(reply) -> str | None:
        """处理器回复 → 纯文本(str 或消息段列表均支持)。"""
        if reply is None:
            return None
        if isinstance(reply, str):
            return reply.strip() or None
        if isinstance(reply, list):
            text = extract_plain_text(reply).strip()
            return text or None
        return str(reply).strip() or None

    async def _try_send_forward(self, bot_id: str, event: GroupMessageEvent, text: str) -> bool:
        """把长文本按字数切块(每块 _forward_chunk_chars 字)作为合并转发节点发送。

        不按行拆分 — 纯按字数分条。失败返回 False(回退普通发送)。
        """
        try:
            chunks = [
                text[i:i + self._forward_chunk_chars]
                for i in range(0, len(text), self._forward_chunk_chars)
            ]
            if len(chunks) < 2:
                return False  # 不足两块不应走到这里
            bot_qq, bot_nick = self._bot_identity(bot_id)
            nodes = [
                {
                    "type": "node",
                    "data": {
                        "user_id": str(bot_qq),
                        "nickname": bot_nick,
                        "content": [{"type": "text", "data": {"text": chunk}}],
                    },
                }
                for chunk in chunks
            ]
            if self._ws is None:
                return False
            await self._ws.send_group_forward_msg(
                bot_id, event.group_id, nodes, source="llm",
            )
            logger.debug(
                f"合并转发回复 bot={bot_id} group={event.group_id} "
                f"nodes={len(nodes)} (每块 {self._forward_chunk_chars} 字)"
            )
            return True
        except Exception as e:
            logger.warning(f"合并转发失败, 回退普通发送: {e}")
            return False

    # 合并转发分块字数(纯按字数分条, 不按行)
    _forward_chunk_chars = 1000

    def _bot_identity(self, bot_id: str) -> tuple[int, str]:
        """当前 bot 的 (QQ 号, 昵称), 用于合并转发节点署名。"""
        if self._ws and self._ws._bot_manager:
            instance = self._ws._bot_manager.get(bot_id)
            if instance is not None:
                return instance.qq or 0, getattr(instance.config, "nickname", "") or bot_id
        return 0, bot_id

    def _get_chat_type(self, event: MessageEvent) -> str:
        if isinstance(event, PrivateMessageEvent):
            return "private"
        return "group"

    def _get_chat_id(self, event: MessageEvent) -> str:
        if isinstance(event, PrivateMessageEvent):
            return str(event.user_id)
        return str(event.group_id)

    async def close(self) -> None:
        """Close all open file writers."""
        for writer in self._writer_registry.values():
            await writer.close()
