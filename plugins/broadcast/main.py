"""Mohobot 广播插件 — 管理员广播消息(预览→确认→广播)。

用法(管理员):
  /广播预览 <内容>                 预览内容(发到配置的预览号私聊+群), 10 分钟内可确认
  /广播确认 [bot_id] [私聊|群聊|全部]  确认并广播(缺省全体 bot、全部类型)
  /广播确认 全体 [私聊|群聊|全部]     全体广播(与缺省 bot_id 等价)
  /广播取消                       取消待确认的广播

广播对象: 指定 bot 的全部好友/全部群; 缺省(或"全体")为全体 bot。
全体广播自动去重: 同一个群即使进了多个 bot 也只发一条(由 bot_id 最小者发送,
仅明确 failed/blocked 时回退; unknown 不重发); 同一好友在多个 bot 的好友列表中也只收一条。
指定单个 bot 广播时不做去重(该 bot 的全部好友/群各发一条)。
预览确认后异步后台广播, 完成后向发起会话汇报已发送/发送失败/未确认/查询失败统计。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from loguru import logger

from mohobot.ws_server import DeliveryResult

TRIGGERS = {"/广播预览", "/广播确认", "/广播取消"}
_CONFIRM_COMMAND = "/广播确认"
_CONFIRM_USAGE = "用法: /广播确认 [bot_id|全体] [私聊|群聊|全部]，也可只填范围。"
_SCOPES = ("私聊", "群聊", "全部")
_ALL_BOTS = ("全体", "全部")

_DEFAULTS = {
    "preview_qq": 3831097597,
    "preview_group": 398870315,
    "confirm_timeout_sec": 600,
    "max_content_len": 2000,
    "send_interval": 0.5,  # 每条间隔(秒), 防风控
}


class Plugin:
    """广播: /广播预览 <内容> → /广播确认 [bot] [类型] → 全量发送。"""

    # 全局指令: 群内多 bot 时只由随机选中的一个 bot 回复(框架去重)
    global_triggers = TRIGGERS

    info = {
        "commands": [
            {"name": "广播预览", "desc": "广播预览 <内容> — 预发送到预览号查看效果(管理员)"},
            {"name": "广播确认", "desc": "广播确认 [bot_id|全体] [私聊|群聊|全部] — 全体广播自动去重(管理员)"},
            {"name": "广播取消", "desc": "取消待确认的广播(管理员)"},
        ],
    }

    _ws_server = None
    _task_supervisor = None
    _admin_ids: list[str] = []

    _DEFAULTS_CFG = dict(_DEFAULTS)

    def __init__(self):
        self.plugin_config: dict = dict(self._DEFAULTS_CFG)
        # 待确认广播: {"content", "bot_id", "scope", "expire", "by"}
        self._pending: dict | None = None
        # 运行中的广播任务计数(防并发)
        self._running = False
        self._running_task: Any = None
        self._running_task_dispatched = False
        self._running_task_pending: dict | None = None

    @classmethod
    def inject_ws_server(cls, ws_server) -> None:
        cls._ws_server = ws_server

    @classmethod
    def inject_task_supervisor(cls, supervisor) -> None:
        cls._task_supervisor = supervisor

    @classmethod
    def inject_admin_ids(cls, admin_ids: list[int] | None) -> None:
        cls._admin_ids = [str(a) for a in (admin_ids or [])]

    def _cfg(self, key: str, default):
        cfg = getattr(self, "plugin_config", None) or {}
        value = cfg.get(key, default)
        return value if value is not None else default

    def _is_admin(self, user_id) -> bool:
        return str(user_id) in set(self._admin_ids)

    @staticmethod
    def _extract_text(event) -> str:
        if isinstance(event.message, str):
            return event.message.strip()
        text = ""
        if isinstance(event.message, list):
            for seg in event.message:
                if isinstance(seg, dict) and seg.get("type") == "text":
                    text += seg.get("data", {}).get("text", "")
        return text.strip()

    @staticmethod
    def _chat_of(event) -> tuple[str, str]:
        from mohobot.models.onebot import GroupMessageEvent
        if isinstance(event, GroupMessageEvent):
            return ("group", str(event.group_id))
        return ("private", str(event.user_id))

    async def on_message(
        self,
        bot_id: str,
        event: Any,
        raw_event: dict[str, Any],
    ) -> tuple[bool, str | None]:
        text = self._extract_text(event)
        if not text or not text.startswith("/广播"):
            return (False, None)
        if not self._is_admin(event.user_id):
            return (True, "❌ 你没有权限执行广播操作。")

        if text.startswith("/广播预览 "):
            content = text[len("/广播预览 "):].strip()
            return await self._preview(bot_id, event, content)
        if text == "/广播预览":
            return (True, "用法: /广播预览 <内容>")
        if text.startswith(_CONFIRM_COMMAND):
            command, *args = text.split()
            if command != _CONFIRM_COMMAND or len(args) > 2:
                return (True, _CONFIRM_USAGE)
            if len(args) == 2:
                target_bot, scope = args
                if scope not in _SCOPES or target_bot in ("私聊", "群聊"):
                    return (True, _CONFIRM_USAGE)
            elif args and args[0] in _SCOPES:
                target_bot, scope = "", args[0]
            else:
                target_bot, scope = (args[0] if args else ""), "全部"
            if target_bot in _ALL_BOTS:
                target_bot = ""
            return await self._confirm(bot_id, event, target_bot, scope)
        if text == "/广播取消":
            if self._pending is None:
                return (True, "当前没有待确认的广播。")
            self._pending = None
            return (True, "已取消待确认的广播。")
        return (False, None)

    # ── 预览 ────────────────────────────────────────────────

    async def _preview(
        self, bot_id: str, event: Any, content: str,
    ) -> tuple[bool, str | None]:
        ws = self._ws_server
        if ws is None:
            return (True, "广播服务未配置。")
        if not content:
            return (True, "广播内容不能为空。")
        max_len = int(self._cfg("max_content_len", 2000))
        if len(content) > max_len:
            return (True, f"❌ 内容过长({len(content)} 字), 上限 {max_len} 字。")

        preview_qq = int(self._cfg("preview_qq", 3831097597))
        preview_group = int(self._cfg("preview_group", 398870315))
        try:
            await ws.send_private_msg(bot_id, preview_qq, f"【广播预览】\n{content}")
            await ws.send_group_msg(bot_id, preview_group, f"【广播预览】\n{content}")
        except Exception as e:
            logger.warning(f"广播预览发送失败: {e}")
            return (True, f"❌ 预览发送失败: {e}")

        timeout = int(self._cfg("confirm_timeout_sec", 600))
        self._pending = {
            "content": content,
            "bot_id": "",  # 空 = 全体 bot(自动去重)
            "scope": "全部",
            "expire": time.time() + timeout,
            "by": (bot_id, *self._chat_of(event)),
        }
        return (
            True,
            "✅ 已发送预览到预览号(私聊 + 群), 请检查效果。\n"
            "确认广播: /广播确认 [bot_id|全体] [私聊|群聊|全部]\n"
            "(全体广播自动去重: 同一群/同一好友只收一条)\n"
            f"取消: /广播取消 ({timeout // 60} 分钟内有效)",
        )

    # ── 确认 ────────────────────────────────────────────────

    async def _confirm(
        self, bot_id: str, event: Any, target_bot: str, scope: str,
    ) -> tuple[bool, str | None]:
        ws = self._ws_server
        if ws is None:
            return (True, "广播服务未配置。")
        if scope not in _SCOPES:
            return (True, _CONFIRM_USAGE)
        if target_bot:
            manager = getattr(ws, "_bot_manager", None)
            list_bot_configs = getattr(manager, "list_bot_configs", None)
            if not callable(list_bot_configs):
                return (True, "❌ 指定的 Bot 未配置，请核对 bot_id 后重试。")
            try:
                bot_configs = list_bot_configs()
                config = next(
                    (item for item in bot_configs
                     if getattr(item, "bot_id", None) == target_bot),
                    None,
                )
            except Exception as e:
                logger.warning(f"广播确认读取 Bot 配置失败: {e}")
                return (True, "❌ 暂时无法读取 Bot 配置，请稍后重试。")
            if config is None:
                return (True, "❌ 指定的 Bot 未配置，请核对 bot_id 后重试。")
            if not getattr(config, "enabled", True):
                return (True, "❌ 指定的 Bot 未启用，请先启用后重试。")
        pending = self._pending
        if pending is None:
            return (True, "当前没有待确认的广播, 请先 /广播预览 <内容>。")
        if time.time() > pending["expire"]:
            self._pending = None
            return (True, "⏰ 待确认的广播已过期, 请重新 /广播预览。")

        content = pending["content"]
        if self._running:
            # 保留 pending: 运行中确认不得静默丢弃新的预览内容,
            # 广播结束后用户可直接重试 /广播确认(复审 P3)。
            return (True, "⚠️ 已有广播任务在进行中, 请稍后再试。")
        # 后台执行广播, 完成后汇报到发起会话。只有任务成功注册后才消费
        # pending；停机中的 supervisor 或调度异常不能丢掉待确认内容。
        ready = asyncio.Event()
        accepted = False

        async def run_confirmed_broadcast() -> None:
            await ready.wait()
            if not accepted:
                return
            await self._run_broadcast(
                bot_id=bot_id, event=event,
                content=content, target_bot=target_bot, scope=scope,
            )

        task_coro = run_confirmed_broadcast()
        try:
            if self._task_supervisor is not None:
                task = self._task_supervisor.create_task(
                    task_coro, name=f"broadcast:{bot_id}", owner="plugins"
                )
            else:
                task = asyncio.create_task(task_coro)
        except BaseException as e:
            if task_coro.cr_frame is not None and task_coro.cr_await is None:
                task_coro.close()
            ready.set()
            if not isinstance(e, Exception):
                raise
            logger.warning(f"广播确认任务注册失败，保留待确认内容: {e}")
            return (True, "❌ 广播任务未能启动，请稍后重试；待确认内容已保留。")

        try:
            if not all(callable(getattr(task, method, None)) for method in (
                "add_done_callback", "cancel", "cancelled", "exception",
            )):
                raise TypeError("调度器返回了无效任务")
            task.add_done_callback(self._broadcast_task_done)
        except BaseException as e:
            try:
                cancel = getattr(task, "cancel", None)
                if callable(cancel):
                    cancel()
                elif task_coro.cr_frame is not None and task_coro.cr_await is None:
                    task_coro.close()
            except Exception:
                logger.exception("广播任务回滚取消失败")
            finally:
                ready.set()
            if not isinstance(e, Exception):
                raise
            logger.warning(f"广播确认任务回调注册失败，已保留待确认内容: {e}")
            return (True, "❌ 广播任务未能启动，请稍后重试；待确认内容已保留。")
        self._running = True
        self._running_task = task
        self._running_task_dispatched = False
        self._running_task_pending = pending
        self._pending = None
        accepted = True
        ready.set()
        return (True, "🚀 已开始广播, 完成后会汇报统计。")

    def _broadcast_task_done(self, task: Any) -> None:
        """Reset state and restore pending when no broadcast body ever started."""
        if task is self._running_task:
            pre_dispatch_failed = not self._running_task_dispatched and (
                task.cancelled() or task.exception() is not None
            )
            if pre_dispatch_failed and self._pending is None:
                self._pending = self._running_task_pending
            self._running_task_pending = None
            self._running_task_dispatched = False
            self._running_task = None
            self._running = False

    # ── 广播执行 ────────────────────────────────────────────

    @staticmethod
    def _build_owner_map(
        per_bot_targets: dict[str, list[dict]],
        id_key: str,
    ) -> tuple[dict[str, list[str]], dict[str, Any]]:
        """把各 bot 的好友/群列表合并为 目标ID → 按 bot_id 升序的负责列表。

        返回 (owner_map, raw_targets): owner_map 的值首元素即首选 bot;
        raw_targets 保留目标的原始字段(发送时用)。
        """
        owner_map: dict[str, list[str]] = {}
        raw_targets: dict[str, Any] = {}
        for bid in sorted(per_bot_targets):
            for item in per_bot_targets[bid]:
                key = str(item.get(id_key))
                owner_map.setdefault(key, []).append(bid)
                raw_targets.setdefault(key, item)
        return owner_map, raw_targets

    async def _send_once(
        self, owner_bots: list[str], target_id: Any, content: str, kind: str,
    ) -> str:
        """按 bot 优先级发送，返回 sent / failed / unknown。

        真实传输层只在明确 ``sent`` 时计成功；只有 ``failed`` / ``blocked``
        能证明当前 Bot 未投递，才允许回退到下一负责 Bot。``unknown`` 表示
        可能已经派发，必须停止回退以避免重复发送。
        """
        status_sender = getattr(self._ws_server, "send_message_with_status", None)
        if not callable(status_sender):
            logger.error("广播传输层缺少投递状态 API，停止发送以避免误报成功")
            return "unknown"

        for bid in owner_bots:
            # Until a definitive status arrives, cancellation is ambiguous and
            # pending must not be restored (the transport may have dispatched).
            dispatched_before_attempt = self._running_task_dispatched
            self._running_task_dispatched = True
            try:
                result = await status_sender(
                    bid, kind, target_id, content, source="auto", ack_timeout=5.0,
                )
            except Exception as e:
                # send_message_with_status 自身已把确定的发送异常转换为 failed；
                # 若状态 API 仍向外抛异常，无法证明消息未派发，按 unknown 处理。
                logger.warning(f"广播发送状态异常({bid} → {target_id}): {e}")
                return "unknown"
            if not isinstance(result, DeliveryResult):
                logger.warning(
                    f"广播发送结果类型无效，不重发({bid} → {target_id}): "
                    f"{type(result).__name__}"
                )
                return "unknown"
            status = str(result.status or "unknown").lower()
            if status == "sent":
                return "sent"
            if status in ("failed", "blocked"):
                # A definitive failure proves this attempt was not delivered;
                # retain any earlier sent/unknown attempt, if there was one.
                self._running_task_dispatched = dispatched_before_attempt
                logger.warning(f"广播发送未成功({bid} → {target_id}): {status}")
                continue
            logger.warning(f"广播发送结果未确认，不重发({bid} → {target_id}): {status}")
            return "unknown"
        return "failed"

    async def _run_broadcast(
        self, *, bot_id: str, event: Any,
        content: str, target_bot: str, scope: str,
    ) -> None:
        ws = self._ws_server
        try:
            bm = getattr(ws, "_bot_manager", None) if ws is not None else None
            if target_bot:
                bots = [target_bot]
            elif bm is not None:
                bots = sorted(b.bot_id for b in bm.all_bots)
            else:
                bots = [bot_id]
            all_mode = not target_bot and len(bots) > 1  # 全体广播: 跨 bot 去重

            interval = float(self._cfg("send_interval", 0.5))
            sent = send_failed = query_failed = unknown = dedup_skipped = 0
            group_sent = private_sent = 0

            async def _do_scope(kind: str) -> None:
                nonlocal sent, send_failed, query_failed, unknown, dedup_skipped
                nonlocal group_sent, private_sent
                action = "get_friend_list" if kind == "private" else "get_group_list"
                id_key = "user_id" if kind == "private" else "group_id"
                # 1) 采集各 bot 的目标列表。None/非成功回执不是“空列表”：
                # 它表示 Bot 不可达或查询失败，必须体现在汇报的失败数中。
                per_bot: dict[str, list[dict]] = {}
                for bid in bots:
                    try:
                        resp = await ws.send_to_bot(
                            bid, action, {}, wait_response=True, timeout=10.0,
                        )
                        if not isinstance(resp, dict):
                            raise RuntimeError("未收到 Bot 查询回执")
                        retcode = resp.get("retcode")
                        status = resp.get("status")
                        if isinstance(retcode, bool) or retcode is None:
                            valid_retcode = False
                        elif isinstance(retcode, (int, str)):
                            try:
                                valid_retcode = int(retcode) == 0
                            except ValueError:
                                valid_retcode = False
                        else:
                            valid_retcode = False
                        if not valid_retcode or status not in (None, "ok", "success"):
                            raise RuntimeError(
                                f"Bot 查询失败(status={status!r}, retcode={retcode!r})"
                            )
                        items = resp.get("data")
                        if not isinstance(items, list):
                            raise RuntimeError("Bot 查询回执缺少目标列表")
                        per_bot[bid] = items
                    except Exception as e:
                        query_failed += 1
                        logger.warning(f"广播-{action}失败({bid}): {e}")
                        per_bot[bid] = []
                if all_mode:
                    owner_map, raw_targets = self._build_owner_map(per_bot, id_key)
                    dedup_skipped += sum(
                        len(owner_list) - 1 for owner_list in owner_map.values()
                        if len(owner_list) > 1
                    )
                else:
                    # 单 bot 模式: 不去重, 全发
                    owner_map, raw_targets = {}, {}
                    for bid, items in per_bot.items():
                        for item in items:
                            owner_map[str(item.get(id_key))] = [bid]
                            raw_targets[str(item.get(id_key))] = item
                # 2) 逐目标发送(首选 bot 失败自动回退)
                for key, owner_bots in owner_map.items():
                    target_id = raw_targets[key].get(id_key)
                    outcome = await self._send_once(owner_bots, target_id, content, kind)
                    if outcome == "sent":
                        sent += 1
                        if kind == "private":
                            private_sent += 1
                        else:
                            group_sent += 1
                    elif outcome == "unknown":
                        unknown += 1
                    else:
                        send_failed += 1
                    await asyncio.sleep(interval)

            if scope in ("私聊", "全部"):
                await _do_scope("private")
            if scope in ("群聊", "全部"):
                await _do_scope("group")

            range_text = f"bot={target_bot}" if target_bot else f"全体({len(bots)} bot, 去重)"
            summary = (
                f"📢 广播完成: 群聊 {group_sent} 条, 私聊 {private_sent} 条, "
                f"发送失败 {send_failed} 条, 结果未确认 {unknown} 条, 查询失败 {query_failed} 次"
                + (f", 去重跳过 {dedup_skipped} 条重复" if all_mode and dedup_skipped else "")
                + f"\n范围: {range_text} 类型={scope}"
            )
            await self._send_to(bot_id, event=event, text=summary)
        except Exception as e:
            logger.error(f"广播执行异常: {e}")
            try:
                await self._send_to(bot_id, event=event, text=f"❌ 广播执行异常: {e}")
            except Exception:
                pass
        finally:
            self._running = False

    async def _send_to(self, bot_id: str, event: Any, text: str) -> None:
        ws = self._ws_server
        if ws is None:
            return
        chat_type, chat_id = self._chat_of(event)
        if chat_type == "group":
            await ws.send_group_msg(bot_id, chat_id, text)
        else:
            await ws.send_private_msg(bot_id, chat_id, text)
