"""私聊主动聊天引擎: 状态持久化、随机窗口调度与主动消息生成发送全流程。

机制移植自 astrbot_plugin_proactive_chat (AGPL-3.0), 适配 mohobot 管线:
- 会话键为 "{bot_id}:{user_id}", 自动跟踪全部私聊(排除名单兜底);
- 调度用 on_tick 轮询持久化的 next_trigger_time, 不引入 APScheduler,
  重启恢复由"到期任务仍在状态文件里"自然保证;
- 生成走 llm_service.chat(合成私聊事件), 发送走 message_handler
  的 send_proactive_reply(与被动回复同形态), 上下文回写只追加 assistant 一条。
"""
from __future__ import annotations

import re
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from .state_store import ProactiveStateStore
from mohobot.models.onebot import PrivateMessageEvent, Sender
from mohobot.utils.llm_diagnostic import LLMDiagnostic
from mohobot.utils.time_utils import TZ_UTC8

from .schedule import (
    is_quiet_time,
    next_non_quiet_time,
    random_interval_seconds,
    render_prompt,
)

# 重启恢复容忍期(秒): 到期未超过该时长的任务照常触发, 超过视为过期清理
_STALE_GRACE_SECONDS = 60
# bot 离线时到期任务的顺延(秒): 避免重连后瞬间补发过期窗口
_OFFLINE_POSTPONE_SECONDS = 300

# LLM 自主决策协议: 模型可在生成阶段选择本次不发([SKIP])或暂停该会话([PAUSE])。
# 指令作为服务端固定段附加(不进可编辑提示词), 避免用户配置覆盖导致协议丢失;
# 标记必须独占整条回复, 解析端容忍括号/空白/大小写变体。
_DECISION_GUIDANCE = (
    "\n\n【发送前自主判断】\n"
    "你并不一定要发送这条主动消息。先结合最近的聊天上下文、当前时间与未回复状态"
    "(当前连续未回复次数: {{unanswered_count}}), 判断现在主动开口是否合适:\n"
    "- 若只是此刻不合适(对方可能在忙、情绪不适合、话题没到开口的时候), "
    "整条回复只输出 [SKIP]: 本轮不发, 稍后会有新机会;\n"
    "- 若上下文已经清楚表明对方不希望你主动打扰(比如连续多次没回复、上次不欢而散、"
    "对方明确说过别再发), 整条回复只输出 [PAUSE]: 主动消息将暂停, 直到对方再回复你;\n"
    "- 标记必须独占整条回复; 若你决定主动开口, 就按前述要求正常生成开场白, 不输出标记。"
)

# LLM 可选排期协议: 模型可把下一次主动消息指定到未来某个具体时间(如明天 18:00)。
# 与决策协议一样作为服务端固定段附加, 保证用户自定义提示词不会覆盖协议本身。
_SCHEDULE_GUIDANCE = (
    "\n\n【可选的延后发送】\n"
    "当前时间是: {{current_time}}。\n"
    "如果你觉得现在不适合开口, 但希望在之后某个具体时间再主动找对方"
    "(例如明天晚上 18:00 或几天后), 可以在整条回复的最后单独写一行:\n"
    "[SCHEDULE: YYYY-MM-DD HH:MM]\n"
    "- 时间按北京时间(UTC+8)填写, 必须晚于当前时间, 且不超过 {{max_schedule_days}} 天;\n"
    "- 若整条回复只有该标记, 本轮不发送正文, 服务端会按该时间安排下一次主动消息;\n"
    "- 若标记前还有正文, 服务端会先发送正文, 再把下一次主动消息安排到该时间。"
)

# 条数约束只作提示词参考, 不实现硬限制; 与排期开关解耦, 始终附加。
_MESSAGE_COUNT_GUIDANCE = (
    "\n\n【主动消息节奏】\n"
    "同一次主动任务尽量不超过 2 条消息; 是否继续、何时继续由你结合上下文自行判断。"
)

_DEFAULT_CONFIG: dict[str, Any] = {
    "enable": True,
    "min_interval_minutes": 30,
    "max_interval_minutes": 600,
    "quiet_hours": "1-7",
    "max_unanswered_times": 4,
    "proactive_prompt": "",
    "exclude_users": [],
    "enable_auto_trigger": False,
    "auto_trigger_after_minutes": 5,
    "tick_interval_sec": 30,
    "enable_llm_choice": True,
    "enable_llm_schedule": True,
    "max_schedule_days": 7,
}


def session_key(bot_id: str, user_id: str) -> str:
    return f"{bot_id}:{user_id}"


class ProactiveEngine:
    """主动聊天引擎。运行时服务通过 get_ref 按名惰性解析(注入时序无关)。"""

    def __init__(
        self,
        *,
        state_path: str | Path,
        config: dict[str, Any] | None = None,
        get_ref: Callable[[str], Any],
        clock: Callable[[], float] = time.time,
    ):
        # state_path 保留旧 JSON 路径的构造兼容性；实时状态写入同目录 SQLite。
        self.state_path = Path(state_path)
        self._store = ProactiveStateStore(self.state_path)
        self._config = dict(_DEFAULT_CONFIG)
        # 状态提交中的排期资格校验与配置更新串行化, 避免提交事务校验后
        # 到 SQLite commit 前发生启停变更。
        self._config_lock = threading.RLock()
        # generation 只随全局启停变化递增；名单资格在目标会话事务内重验，
        # 避免修改其他用户的名单使本会话丢失登记/排期。epoch 随任意配置
        # 变化递增，用于丢弃旧配置生成的内容并恢复仍被允许会话的排期。
        self._config_generation = 0
        self._config_epoch = 0
        self._closed = False
        self._pending_disable_cleanup = False
        self.update_config(config or {})
        self._get_ref = get_ref
        self._clock = clock
        self.plugin_start_time = clock()
        # 正在执行主动流程的会话(防重入; on_tick 本身串行, 此为兜底)
        self._busy: set[str] = set()

    # ── 配置 ──────────────────────────────────────────────

    def update_config(self, config: dict[str, Any]) -> None:
        with self._config_lock:
            updated = dict(self._config, **(config or {}))
            if updated != self._config:
                self._config_epoch += 1
                if updated.get("enable", True) != self._config.get("enable", True):
                    # 停用后重新启用也不能复活此前认领的任务。
                    self._config_generation += 1
                self._config = updated
            if not updated.get("enable", True):
                self._pending_disable_cleanup = True

    def _cfg(self) -> dict[str, Any]:
        return self._config

    def tick_interval(self) -> int:
        """周期轮询间隔(秒), 下限 5 秒。"""
        return max(5, int(self._config.get("tick_interval_sec", 30) or 30))

    def _ref(self, name: str) -> Any:
        return self._get_ref(name)

    def _exclude_set(self) -> set[str]:
        return {str(u) for u in (self._cfg().get("exclude_users") or [])}

    def _tracks_user(self, user_id: str) -> bool:
        """当前配置下该用户是否仍会被主动聊天跟踪(未停用/未排除)。"""
        return (not self._closed and bool(self._cfg().get("enable", True))
                and str(user_id) not in self._exclude_set())

    # ── 状态读写 ──────────────────────────────────────────

    async def _mutate_state(self, fn: Callable[[dict], None]) -> dict:
        """启动/批量维护兼容入口；热路径使用 _mutate_session。"""
        return await self._store.mutate_all(fn)

    async def _mutate_session(self, key: str, fn: Callable[[dict], None], *,
                              expected_revision: int | None = None,
                              generation: int | None = None,
                              extra_guard: Callable[[], bool] | None = None,
                              transaction_lock=None) -> dict | None:
        def _guard() -> bool:
            return (not self._closed
                    and (generation is None or generation == self._config_generation)
                    and (extra_guard is None or extra_guard()))
        return await self._store.mutate(
            key, fn, expected_revision=expected_revision, guard=_guard,
            transaction_lock=transaction_lock,
        )

    async def _read_session(self, key: str) -> dict | None:
        return await self._store.get(key)

    async def _read_sessions(self) -> dict[str, dict[str, Any]]:
        return await self._store.read_all()

    async def close(self) -> None:
        with self._config_lock:
            self._closed = True
            self._config_generation += 1
            self._config_epoch += 1
        await self._store.close()

    # ── 事件钩子 ──────────────────────────────────────────

    async def on_private_message(self, bot_id: str, user_id: str,
                                 sender_name: str = "") -> None:
        """用户私聊消息到达: 登记/重置计数/取消待发任务并排下一次随机窗口。"""
        user_id = str(user_id)
        cfg = self._cfg()
        if self._closed or not cfg.get("enable", True):
            return
        key = session_key(bot_id, user_id)
        now = self._clock()
        generation = self._config_generation

        if user_id in self._exclude_set():
            # 排除名单可能在删除提交前被撤销; 事务内重验排除与代次, 旧删除
            # 不能删掉随后产生的允许会话。
            await self._mutate_session(
                key, lambda state: state.get("sessions", {}).pop(key, None),
                generation=generation,
                extra_guard=lambda: user_id in self._exclude_set(),
            )
            return

        interval = random_interval_seconds(
            cfg.get("min_interval_minutes", 30), cfg.get("max_interval_minutes", 600),
        )

        def _update(state: dict) -> None:
            sessions = state.setdefault("sessions", {})
            entry = sessions.get(key) if isinstance(sessions.get(key), dict) else {}
            entry["last_message_time"] = now
            entry["unanswered_count"] = 0
            entry.pop("auto_trigger_at", None)
            if sender_name:
                entry["sender_name"] = sender_name
            entry["last_scheduled_at"] = now
            entry["next_trigger_time"] = now + interval
            sessions[key] = entry

        await self._mutate_session(
            key, _update, generation=generation,
            extra_guard=lambda: self._tracks_user(user_id),
        )

    async def on_startup(self) -> None:
        """启动维护: 清理过期任务、武装冷启动自动触发。"""
        cfg = self._cfg()
        if not cfg.get("enable", True):
            return
        now = self._clock()
        exclude = self._exclude_set()
        auto_minutes = int(cfg.get("auto_trigger_after_minutes", 5) or 5)
        auto_enabled = bool(cfg.get("enable_auto_trigger", False))

        def _update(state: dict) -> None:
            sessions = state.setdefault("sessions", {})
            for key in list(sessions.keys()):
                entry = sessions.get(key)
                if not isinstance(entry, dict):
                    del sessions[key]
                    continue
                bot_id, _, user_id = key.partition(":")
                if user_id in exclude:
                    del sessions[key]
                    continue
                next_trigger = entry.get("next_trigger_time")
                if isinstance(next_trigger, (int, float)) and next_trigger < now - _STALE_GRACE_SECONDS:
                    # 停机期间过期的任务不再补发, 交给自动触发/下次消息重建
                    entry.pop("next_trigger_time", None)
                if (
                    auto_enabled
                    and "next_trigger_time" not in entry
                    and self._within_cap(entry, cfg)
                ):
                    entry["auto_trigger_at"] = now + auto_minutes * 60

        await self._mutate_state(_update)

    # ── 周期调度 ──────────────────────────────────────────

    async def tick(self) -> None:
        if self._closed:
            return
        cfg = self._cfg()
        if not cfg.get("enable", True):
            if self._pending_disable_cleanup:
                generation = self._config_generation

                def _clear_disabled(state):
                    if (not self._closed and generation == self._config_generation
                            and not self._cfg().get("enable", True)):
                        self._clear_all_pending(state)

                await self._mutate_state(_clear_disabled)
                if generation == self._config_generation:
                    self._pending_disable_cleanup = False
            return
        if self._pending_disable_cleanup:
            self._pending_disable_cleanup = False

        now = self._clock()
        # 只查询索引中已到期的键；单任务各自读取目标行。
        due, auto_due = await self._store.due(now)
        for key in auto_due:
            await self._handle_auto_trigger(key, cfg, now)
        for key in due:
            if key in self._busy:
                continue
            await self._run_session(key, cfg, now)

    @staticmethod
    def _clear_all_pending(state: dict) -> None:
        for entry in (state.get("sessions") or {}).values():
            if isinstance(entry, dict):
                entry.pop("next_trigger_time", None)
                entry.pop("auto_trigger_at", None)

    def _within_cap(self, entry: dict, cfg: dict) -> bool:
        max_unanswered = int(cfg.get("max_unanswered_times", 4) or 0)
        if max_unanswered <= 0:
            return True
        return int(entry.get("unanswered_count", 0) or 0) < max_unanswered

    async def _handle_auto_trigger(self, key: str, cfg: dict, now: float) -> None:
        """冷启动自动触发到点: 启动后该会话始终无消息才创建任务, 否则放弃。"""
        cfg = self._cfg()
        if self._closed or not cfg.get("enable", True):
            return
        _, _, user_id = key.partition(":")
        generation = self._config_generation

        def _update(state: dict) -> None:
            entry = state.get("sessions", {}).get(key)
            if not isinstance(entry, dict):
                return
            trigger = entry.get("auto_trigger_at")
            if not isinstance(trigger, (int, float)) or trigger > now:
                return
            entry.pop("auto_trigger_at", None)
            if user_id in self._exclude_set() or key in self._busy:
                return
            last_message = entry.get("last_message_time", 0)
            # 启动后用户来过消息 → 观察钩子已排程, 放弃自动触发
            if last_message and last_message >= self.plugin_start_time:
                return
            if not self._within_cap(entry, cfg):
                return
            entry["last_scheduled_at"] = now
            entry["next_trigger_time"] = now + random_interval_seconds(
                cfg.get("min_interval_minutes", 30), cfg.get("max_interval_minutes", 600),
            )

        await self._mutate_session(key, _update, generation=generation)

    async def _reschedule(self, key: str, now: float, *,
                          expected_revision: int, generation: int) -> None:
        fresh = self._cfg()
        interval = random_interval_seconds(
            fresh.get("min_interval_minutes", 30),
            fresh.get("max_interval_minutes", 600),
        )

        def _update(state: dict) -> None:
            entry = state["sessions"][key]
            entry["last_scheduled_at"] = now
            entry["next_trigger_time"] = now + interval

        await self._mutate_session(
            key, _update, expected_revision=expected_revision, generation=generation,
            extra_guard=lambda: self._tracks_user(key.partition(":")[2]),
        )

    # ── 单会话主动消息流程 ────────────────────────────────

    async def _run_session(self, key: str, cfg: dict, now: float) -> None:
        cfg = self._cfg()
        bot_id, _, user_id = key.partition(":")
        if (self._closed or not self._cfg().get("enable", True)
                or user_id in self._exclude_set() or key in self._busy):
            return
        generation = self._config_generation
        epoch = self._config_epoch
        revision: int | None = None

        async def mutate(fn):
            if revision is None:
                return None
            return await self._mutate_session(
                key, fn, expected_revision=revision, generation=generation,
                extra_guard=lambda: self._tracks_user(user_id),
            )

        async def reschedule(when):
            if revision is not None:
                await self._reschedule(
                    key, when, expected_revision=revision, generation=generation,
                )

        async def rearm():
            """配置内容变更后放弃本轮结果, 但把仍属于本任务的会话重新排期。"""
            fresh = self._cfg()
            when = self._clock()
            interval = random_interval_seconds(
                fresh.get("min_interval_minutes", 30),
                fresh.get("max_interval_minutes", 600),
            )

            def _update(state: dict) -> None:
                entry = state["sessions"].get(key)
                if not isinstance(entry, dict):
                    return
                entry["last_scheduled_at"] = when
                entry["next_trigger_time"] = when + interval

            await self._mutate_session(
                key, _update, expected_revision=revision,
                generation=generation,
                extra_guard=lambda: self._tracks_user(user_id),
            )

        def owns(snapshot):
            """仍是本任务认领的那一行(未删除重建、无新消息)。"""
            return (not self._closed and isinstance(snapshot, dict)
                    and snapshot.get("_revision") == revision)

        self._busy.add(key)
        try:
            entry = await self._read_session(key)
            if (not isinstance(entry, dict) or "next_trigger_time" not in entry
                    or entry["next_trigger_time"] > now):
                return  # 用户消息已取消/重排为未来任务
            revision = entry["_revision"]

            # 查询异常与确认封禁不同：都禁止本次生成/发送，但前者保留会话重试。
            banned = await self._is_banned_key(key)
            if banned is None:
                await mutate(_set_next_trigger_if_idle(
                    key, max(entry["next_trigger_time"], now + self.tick_interval()),
                    entry.get("last_message_time", 0),
                ))
                return
            if banned:
                await mutate(lambda st: st.get("sessions", {}).pop(key, None))
                logger.debug(f"[主动消息] 跳过已封禁会话: {key}")
                return

            # 封禁查询是 await 边界: 采用最新配置再做免打扰/上限判断。
            cfg = self._cfg()

            bot_manager = self._ref("bot_manager")
            instance = bot_manager.get(bot_id) if bot_manager else None
            # issue #131: 禁用/已被重连替换的连接不得再生成主动消息(禁用 bot
            # 的入站事件会被丢弃, 但主动聊天是独立定时器, 必须自己查开关)。
            if (
                instance is None
                or getattr(instance, "stale", False)
                or not self._bot_enabled(instance)
            ):
                # bot 离线: 顺延而不是反复消耗窗口, 避免重连后过期补发
                overdue = now - entry["next_trigger_time"]
                if overdue > _OFFLINE_POSTPONE_SECONDS:
                    logger.info(f"[主动消息] {key} bot 未连接/已停用, 顺延 {_OFFLINE_POSTPONE_SECONDS}s")
                    await mutate(_set_next_trigger(key, now + _OFFLINE_POSTPONE_SECONDS))
                return

            bot_config = deepcopy(getattr(instance, "config", None))
            llm = self._ref("llm_service")
            # 与普通聊天共用 provider / bot override / 旧配置的解析顺序。
            if llm is None or not llm.is_chat_available(bot_config):
                if now - entry["next_trigger_time"] > _OFFLINE_POSTPONE_SECONDS:
                    logger.warning(f"[主动消息] {key} LLM 未就绪, 顺延 {_OFFLINE_POSTPONE_SECONDS}s")
                    await mutate(_set_next_trigger(key, now + _OFFLINE_POSTPONE_SECONDS))
                return

            if is_quiet_time(cfg.get("quiet_hours", "1-7")):
                await reschedule(now)
                return

            if not self._within_cap(entry, cfg):
                # 达到未回复上限: 暂停(用户回复时由观察钩子归零恢复)。
                # 仅当待发任务仍是读到的那一个才清, 避免覆盖用户刚回复的重排
                planned_trigger = entry["next_trigger_time"]
                await mutate(_clear_pending_if(key, planned_trigger))
                return

            context_manager = self._ref("context_manager")
            persona_service = self._ref("persona_service")
            if context_manager is None or persona_service is None:
                if now - entry["next_trigger_time"] > _OFFLINE_POSTPONE_SECONDS:
                    logger.warning(f"[主动消息] {key} 上下文/人设服务未注入, 顺延 {_OFFLINE_POSTPONE_SECONDS}s")
                    await mutate(_set_next_trigger(key, now + _OFFLINE_POSTPONE_SECONDS))
                return

            # 捕获会话一致性快照(与被动回复同机制)
            session = await context_manager.capture_session(bot_id, "private", user_id)
            context = await context_manager.load_context(
                bot_id, "private", user_id,
                session_id=session["id"], generation=session["generation"],
            )
            gen_start_message_time = entry.get("last_message_time", 0)
            unanswered_count = int(entry.get("unanswered_count", 0) or 0)

            # 消耗本次触发: 仅当待发任务仍是读到的那一个才清(CAS),
            # 用户恰在此时回复时其重排不被覆盖; 生成后由窗口检查丢弃
            planned_trigger = entry["next_trigger_time"]
            claimed = await mutate(_clear_pending_if(key, planned_trigger))
            if claimed is None or "next_trigger_time" in claimed:
                return
            revision = claimed["_revision"]

            event, prompt = self._build_synthetic_event(
                instance, user_id, entry, unanswered_count,
            )
            persona = persona_service.resolve(bot_config, session.get("persona_id", ""))
            try:
                reply, _tool_results = await llm.chat(
                    bot_id=bot_id,
                    event=event,
                    context=context,
                    raw_event={
                        "post_type": "message", "message_type": "private",
                        "user_id": int(user_id), "self_id": int(getattr(instance, "qq", 0) or 0),
                    },
                    bot_config=bot_config,
                    persona_content=persona["content"],
                )
            except Exception as exc:
                logger.warning(f"[主动消息] {key} LLM 生成失败: {exc}")
                reply = None
            # 诊断文案(未配置/调用失败/空响应)不是主动消息正文: 不发送、不计数、正常重排。
            # 必须在 strip() 之前判断, 字符串运算会丢掉 LLMDiagnostic 标记。
            if isinstance(reply, LLMDiagnostic):
                logger.warning(f"[主动消息] {key} LLM 未产出有效内容, 本次不发送: {reply[:80]}")
                await reschedule(self._clock())
                return
            reply = (reply or "").strip()
            scheduled_at: float | None = None
            if self._cfg().get("enable_llm_schedule", True):
                schedule_raws, reply = self._extract_schedule(reply)
                reply = reply.strip()
                # 多个标记时取第一个“可解析且校验通过”的, 避免最后一个写坏的
                # 标记把前面合法排期一起丢掉。
                for schedule_raw in schedule_raws:
                    scheduled_at = self._resolve_schedule(schedule_raw, cfg, self._clock())
                    if scheduled_at is not None:
                        logger.info(f"[主动消息] {key} 模型排期下一次主动消息: {schedule_raw!r}")
                        break
            if not reply and scheduled_at is None:
                await reschedule(self._clock())
                return

            # 生成窗口内用户来过新消息 → 丢弃, 观察钩子已重排。
            latest = await self._read_session(key)
            if not owns(latest):
                logger.info(f"[主动消息] {key} 生成期间用户发来新消息, 丢弃本次主动消息")
                return
            # 全局启停使旧任务失去所有权；名单/内容变化由 epoch 分支
            # 按目标用户当前资格处理，不影响其他仍被允许用户的后续排期。
            if generation != self._config_generation:
                logger.info(f"[主动消息] {key} 生成期间插件启用状态变化, 丢弃本次主动消息")
                return
            # 内容型变化只换提示词: 会话仍归本任务, 必须按新配置重新排期,
            # 否则该行已无待发触发, 会永久停摆。
            if epoch != self._config_epoch:
                if self._tracks_user(user_id):
                    logger.info(f"[主动消息] {key} 生成期间配置已变更, 丢弃本次内容并重新排期")
                    await rearm()
                return

            if not reply:
                # 只有排期标记: 本轮不发送、不计数, 直接安排下一次。
                # CAS: 生成期间用户已回复或被移出跟踪时, 不覆盖观察钩子的新状态。
                await mutate(_set_next_trigger_if_idle(
                    key, scheduled_at, gen_start_message_time))
                return

            # LLM 自主决策(可关): [SKIP]=本次不发(不计数, 正常重排);
            # [PAUSE]=暂停该会话(待发任务已消耗, 不再重排即暂停, 对方回复后自动恢复);
            # 标记附带正文时剥标记按正文发送, 不视为拒绝。
            reply_after_marker = reply
            if self._cfg().get("enable_llm_choice", True):
                choice, reply_after_marker = self._parse_choice(reply)
                if choice and not reply_after_marker:
                    if choice == "skip":
                        logger.info(f"[主动消息] {key} 模型判断此刻不适合主动开口, 本次跳过")
                        if scheduled_at is not None:
                            await mutate(_set_next_trigger_if_idle(
                                key, scheduled_at, gen_start_message_time))
                        else:
                            await reschedule(self._clock())
                    else:
                        logger.info(f"[主动消息] {key} 模型判断对方不希望被打扰, 暂停主动消息(对方回复后恢复)")
                    return
                reply = reply_after_marker or reply

            # issue #131: 生成/决策是长等待, 期间 bot 可能被禁用、插件可能被
            # 关闭、用户可能被封禁。实际发送前必须重验, 否则停用后仍会发出
            # 生成中的主动消息, 绕过开关与封禁策略。
            if not self._cfg().get("enable", True):
                logger.info(f"[主动消息] {key} 插件生成期间已停用, 丢弃本次主动消息")
                return
            current_manager = self._ref("bot_manager")
            current_instance = current_manager.get(bot_id) if current_manager else None
            if (
                current_instance is None
                or getattr(current_instance, "stale", False)
                or not self._bot_enabled(current_instance)
            ):
                logger.info(f"[主动消息] {key} bot 生成期间离线/被停用, 丢弃本次主动消息")
                return
            banned = await self._is_banned_key(key)
            if banned is None:
                await mutate(_set_next_trigger_if_idle(
                    key, self._clock() + self.tick_interval(), gen_start_message_time,
                ))
                return
            if banned:
                await mutate(
                    lambda st: st.get("sessions", {}).pop(key, None))
                logger.info(f"[主动消息] {key} 发送前检测到封禁, 丢弃本次主动消息")
                return

            # 封禁查询也是 await；相同时间戳的新来信/删除重建同样会改变 revision。
            latest = await self._read_session(key)
            if not owns(latest):
                return
            if generation != self._config_generation:
                logger.info(f"[主动消息] {key} 发送前插件启用状态变化, 丢弃本次主动消息")
                return
            if epoch != self._config_epoch:
                if self._tracks_user(user_id):
                    logger.info(f"[主动消息] {key} 发送前配置已变更, 丢弃本次内容并重新排期")
                    await rearm()
                return
            display = await self._send(bot_id, user_id, event, reply)
            if not display:
                await reschedule(self._clock())
                return

            # 消息已发出: 上下文补记总是做; 但分段发送可耗时数秒,
            # 若用户在生成/发送期间回复, 计数与重排交给观察钩子(已归零重排)。
            # 配置变化不算用户回复, 已发出的消息仍计数(停用/新上限只影响排期)。
            latest = await self._read_session(key)
            user_replied = latest is not None and not (
                isinstance(latest, dict) and latest.get("_revision") == revision
            )

            context_manager = self._ref("context_manager")
            if context_manager is not None:
                try:
                    await context_manager.append_context(
                        bot_id, "private", user_id,
                        [{
                            "role": "assistant",
                            "content": display,
                            "timestamp": int(self._clock()),
                        }],
                        session_id=session["id"], generation=session["generation"],
                    )
                except Exception as exc:
                    logger.warning(f"[主动消息] {key} 上下文回写失败(继续调度): {exc}")

            if user_replied:
                logger.info(f"[主动消息] {key} 发送期间用户已回复, 不计数不重排")
                return

            fresh = self._cfg()
            now = self._clock()
            if scheduled_at is not None:
                # 模型显式排期优先; 上限仍在到期触发时硬校验。
                next_trigger = scheduled_at
                pause = False
            else:
                next_trigger = now + random_interval_seconds(
                    fresh.get("min_interval_minutes", 30),
                    fresh.get("max_interval_minutes", 600),
                )
                # 生成/发送期间热更新的上限或停用立刻生效: 已发送的消息仍计数,
                # 但不再安排下一次触发(停用清理同样会清掉待发触发)。
                pause = not self._within_cap(
                    {"unanswered_count": unanswered_count + 1}, fresh,
                )
            # CAS: 读状态与写状态之间是 await 边界, 用户在缝隙里回复时
            # 不能把观察钩子刚写入的归零/重排覆盖掉。消息确实已发出, 计数应回写;
            # 但发送期间停用或停用后重启用都使本轮失去排期资格。此检查也放在
            # 状态行事务内, 因为 disable cleanup 可能已执行, 不会再移除本次新排期。
            await self._mutate_session(
                key,
                _record_sent_if_idle(
                    key,
                    expected_last_message_time=gen_start_message_time,
                    unanswered_count=unanswered_count,
                    now=now,
                    next_trigger=next_trigger,
                    pause=pause,
                    allow_schedule=lambda: (
                        generation == self._config_generation
                        and bool(self._cfg().get("enable", True))
                    ),
                ),
                expected_revision=revision,
                transaction_lock=self._config_lock,
            )
            schedule_note = f", 下一次排期: {scheduled_at:.0f}" if scheduled_at is not None else ""
            logger.info(
                f"[主动消息] {key} 第 {unanswered_count + 1} 次主动消息已发送, "
                f"未回复计数: {unanswered_count + 1}{schedule_note}",
            )
        except Exception as exc:
            logger.error(f"[主动消息] {key} 主动消息流程异常: {exc}")
            try:
                await reschedule(self._clock())
            except Exception as reschedule_exc:
                logger.error(f"[主动消息] {key} 异常后重调度失败: {reschedule_exc}")
        finally:
            self._busy.discard(key)

    def _build_synthetic_event(
        self, instance: Any, user_id: str, entry: dict, unanswered_count: int,
    ) -> tuple[PrivateMessageEvent, str]:
        """构造合成私聊事件: 提示词作为当轮用户输入, 不写入上下文。"""
        max_schedule_days = int(self._cfg().get("max_schedule_days", 7) or 7)
        prompt = render_prompt(
            self._cfg().get("proactive_prompt", ""), unanswered_count,
            max_schedule_days=max_schedule_days,
        )
        if self._cfg().get("enable_llm_choice", True):
            # 自主决策协议是服务端固定段: 渲染占位符后整体附加
            prompt += render_prompt(_DECISION_GUIDANCE, unanswered_count)
        if self._cfg().get("enable_llm_schedule", True):
            prompt += render_prompt(
                _SCHEDULE_GUIDANCE, unanswered_count,
                max_schedule_days=max_schedule_days,
            )
        # “单任务尽量≤2条”只作提示词参考, 与排期开关解耦。
        prompt += render_prompt(_MESSAGE_COUNT_GUIDANCE, unanswered_count)
        sender_name = str(entry.get("sender_name") or f"User-{user_id}")
        event = PrivateMessageEvent(
            time=int(self._clock()),
            self_id=int(getattr(instance, "qq", 0) or 0),
            post_type="message",
            message_type="private",
            user_id=int(user_id),
            message=[{"type": "text", "data": {"text": prompt}}],
            raw_message=prompt,
            sender=Sender(user_id=int(user_id), nickname=sender_name),
        )
        return event, prompt

    _CHOICE_RE = re.compile(r"[\[【(（]\s*(skip|pause)\s*[\]】)）]", re.IGNORECASE)
    _SCHEDULE_OPENERS = {"[": "]", "【": "】", "(": ")", "（": "）"}
    # 必须带冒号, 避免把 "我看了下 [schedule of the day] 这个表" 当标记剥掉。
    _SCHEDULE_PREFIX_RE = re.compile(r"[\[【(（]\s*schedule\s*[:：]", re.IGNORECASE)
    _SCHEDULE_DATETIME_RE = re.compile(
        r"^\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)"
    )

    def _extract_schedule(self, reply: str) -> tuple[list[str], str]:
        """提取全部排期标记, 返回 (时间文本列表, 剥除标记后的正文)。

        按配对的括号整段剥除: 标记内允许出现补充说明
        (如 ``[SCHEDULE: 2026-10-31 18:00（明天傍晚）]``), 不能因内层
        括号提前截断而把残留的 ``]`` 当正文发出。
        """
        spans: list[tuple[int, int, str]] = []
        for match in self._SCHEDULE_PREFIX_RE.finditer(reply):
            opener = reply[match.start()]
            closer = self._SCHEDULE_OPENERS.get(opener)
            if closer is None:
                continue
            # 按同种括号的深度配对: 标记内允许同种嵌套
            # (如 "[SCHEDULE: ... [明天]]"), 不能只找第一个闭括号。
            end = -1
            depth = 1
            pos = match.end()
            while pos < len(reply):
                ch = reply[pos]
                if ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        end = pos
                        break
                pos += 1
            if end < 0:
                continue
            content = reply[match.end():end].strip()
            datetime_match = self._SCHEDULE_DATETIME_RE.match(content)
            raw = datetime_match.group(1) if datetime_match else content
            spans.append((match.start(), end + 1, raw.strip()))
        if not spans:
            return [], reply
        parts: list[str] = []
        last = 0
        for start, end, _raw in spans:
            parts.append(reply[last:start])
            last = end
        parts.append(reply[last:])
        return [raw for _start, _end, raw in spans], "".join(parts).strip()

    @staticmethod
    def _parse_schedule_time(raw: str) -> float | None:
        """把标记里的时间文本解析成 UTC+8 时间戳; 无法解析返回 None。"""
        text = str(raw or "").strip()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
                    "%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=TZ_UTC8).timestamp()
            except ValueError:
                continue
        return None

    def _resolve_schedule(self, raw: str, cfg: dict, now: float) -> float | None:
        """校验 LLM 排期: 不早于最小间隔、不超过日历天上限, 并避开免打扰。"""
        target = self._parse_schedule_time(raw)
        if target is None:
            logger.info(f"[主动消息] 忽略无法解析的排期标记: {raw!r}")
            return None
        max_days = max(1, int(cfg.get("max_schedule_days", 7) or 7))
        now_dt = datetime.fromtimestamp(now, TZ_UTC8)
        target_dt = datetime.fromtimestamp(target, TZ_UTC8)
        if target <= now + 60:
            logger.info(f"[主动消息] 忽略已过期或过近的排期标记: {raw!r}")
            return None
        # 排期不能绕过随机窗口下限, 否则模型可借 [SCHEDULE] 每隔 1~2 分钟
        # 反复触发。早于下限时顺延到下限, 而不是静默丢弃。
        min_gap = max(60, int(cfg.get("min_interval_minutes", 30) or 30) * 60)
        if target < now + min_gap:
            logger.info(
                f"[主动消息] 排期早于最小间隔({min_gap // 60} 分钟), 已顺延"
            )
            target = now + min_gap
            target_dt = datetime.fromtimestamp(target, TZ_UTC8)
        # 按“日历天”而不是滚动 24h 判断, 与“明天/几天后”的直觉一致。
        if (target_dt.date() - now_dt.date()).days > max_days:
            logger.info(f"[主动消息] 忽略超过 {max_days} 天的排期标记: {raw!r}")
            return None
        quiet_hours = cfg.get("quiet_hours", "1-7")
        if is_quiet_time(quiet_hours, target_dt):
            moved = next_non_quiet_time(quiet_hours, target_dt)
            if is_quiet_time(quiet_hours, moved):
                logger.info("[主动消息] 配置为全天免打扰, 忽略排期标记")
                return None
            target_dt = moved
            target = moved.timestamp()
            if (target_dt.date() - now_dt.date()).days > max_days:
                logger.info(f"[主动消息] 排期挪出免打扰时段后超出 {max_days} 天, 已忽略")
                return None
        return target

    def _parse_choice(self, reply: str) -> tuple[str | None, str]:
        """解析 LLM 的自主决策标记。

        返回 (choice, 剥除标记后的剩余文本):
        - choice='skip'/'pause': 剩余文本为空 → 按决策处理;
        - choice=None: 无标记, 剩余文本即原回复;
        标记附带正文时返回剩余正文, 由调用方按普通消息发送。
        """
        markers = self._CHOICE_RE.findall(reply)
        if not markers:
            # 容忍无括号的裸标记(去空白/标点后精确等于 skip/pause)
            normalized = re.sub(r"[\s\[\]【】()（）。，,!！?？:：;；]+", "", reply).lower()
            if normalized == "skip":
                return "skip", ""
            if normalized == "pause":
                return "pause", ""
            return None, reply
        remaining = self._CHOICE_RE.sub("", reply).strip()
        kind = markers[-1].lower()
        if remaining:
            return kind, remaining  # 标记附带正文: 按正文发送
        return kind, ""

    @staticmethod
    def _bot_enabled(instance: Any) -> bool:
        """bot 配置开关(config.enabled); 实例/配置缺失时保守视为不可发送。"""
        config = getattr(instance, "config", None)
        return config is not None and bool(getattr(config, "enabled", True))

    async def _is_banned_key(self, key: str) -> bool | None:
        """True=确认封禁、False=未封禁、None=查询失败(本轮禁止发送并重试)。"""
        store = self._ref("ban_store")
        if store is None:
            return False
        parts = str(key).split(":")
        if len(parts) < 2:
            return False
        if len(parts) >= 3 and parts[-2] in ("private", "group"):
            # bot:private:123 / bot:group:456
            chat_type, target = parts[-2], parts[-1]
            scope = "private" if chat_type == "private" else "group"
        else:
            # 主动聊天会话键为 ``bot_id:user_id``(session_key), 属私聊
            scope, target = "private", parts[-1]
        try:
            banned, _reason = await store.is_banned(f"{scope}:{target}", str(target))
        except Exception as exc:  # noqa: BLE001 - 查询失败时保守跳过
            # issue #131: 封禁状态未知时 fail-closed(旧实现 fail-open 会
            # 绕过封禁继续发送), 并升为 warning 便于发现 BanStore 故障。
            logger.warning(f"[主动消息] 封禁检查失败, 保留会话稍后重试({key}): {exc}")
            return None
        return bool(banned)

    async def _send(self, bot_id: str, user_id: str, event: PrivateMessageEvent,
                    reply: str) -> str:
        """发送主动消息; 优先走消息处理器(与被动回复同形态), 兜底 WS 直发。"""
        message_handler = self._ref("message_handler")
        if message_handler is not None and hasattr(message_handler, "send_proactive_reply"):
            try:
                return await message_handler.send_proactive_reply(bot_id, event, reply)
            except Exception as exc:
                logger.warning(f"[主动消息] {bot_id}:{user_id} 管线发送失败: {exc}")
                return ""
        ws_server = self._ref("ws_server")
        if ws_server is None:
            return ""
        # issue #131: 兜底 WS 直发也必须过统一 enabled 保护, 否则插件/handler
        # 装配异常时会绕过 bot 开关向已停用账号发消息。
        bot_manager = self._ref("bot_manager")
        instance = bot_manager.get(bot_id) if bot_manager else None
        if instance is None or getattr(instance, "stale", False) or not self._bot_enabled(instance):
            logger.info(f"[主动消息] {bot_id}:{user_id} bot 未连接/已停用, 兜底发送跳过")
            return ""
        # 已知缺口: 兜底 WS 直发不经过 MessageHandler 的 OOC 三防。仅当
        # message_handler 未注入或没有 send_proactive_reply 时走到这里;
        # 正常路径已由 handler 治理。此处不在本 PR 范围内。
        await ws_server.send_private_msg(bot_id, user_id, reply, source="llm")
        return reply


def _set_next_trigger(key: str, when: float) -> Callable[[dict], None]:
    def _update(state: dict) -> None:
        if when is None:  # 防 None 写入后 tick/自动触发都无法处理的“永久挂起”
            return
        entry = state.setdefault("sessions", {}).setdefault(key, {})
        entry["next_trigger_time"] = when
    return _update


def _set_next_trigger_if_idle(
    key: str, when: float, expected_last_message_time: float,
) -> Callable[[dict], None]:
    """仅当生成窗口内用户没有新消息、会话仍存在时写入排期。

    避免仅排期分支在 await 缝隙里覆盖观察钩子的归零重排, 也不会把
    被 exclude_users 删除的会话重新建出来。
    """
    def _update(state: dict) -> None:
        if when is None:
            return
        entry = state.get("sessions", {}).get(key)
        if not isinstance(entry, dict):
            return
        if entry.get("last_message_time", 0) > expected_last_message_time:
            return
        entry["next_trigger_time"] = when
    return _update


def _record_sent_if_idle(
    key: str,
    *,
    expected_last_message_time: float,
    unanswered_count: int,
    now: float,
    next_trigger: float,
    pause: bool = False,
    allow_schedule: Callable[[], bool] | None = None,
) -> Callable[[dict], None]:
    """消息已发出后的计数/排期写入, 同样带用户回复 CAS。

    pause=True 表示发送后按当前配置不应再安排下一次(达到未回复上限或已停用):
    计数照常增加(消息已实际发出), 但移除待发触发。
    """
    def _update(state: dict) -> None:
        entry = state.get("sessions", {}).get(key)
        if not isinstance(entry, dict):
            return
        if entry.get("last_message_time", 0) > expected_last_message_time:
            return
        entry["unanswered_count"] = unanswered_count + 1
        entry["last_scheduled_at"] = now
        if pause or (allow_schedule is not None and not allow_schedule()):
            entry.pop("next_trigger_time", None)
            entry.pop("auto_trigger_at", None)
        else:
            entry["next_trigger_time"] = next_trigger
    return _update


def _clear_pending_if(key: str, planned_trigger: float) -> Callable[[dict], None]:
    """CAS 清除待发任务: 仅当 next_trigger_time 仍是计划值时清除。

    用户恰在消耗瞬间回复时, 观察钩子刚写入的新触发时间不会被覆盖。
    """
    def _update(state: dict) -> None:
        entry = (state.get("sessions", {}).get(key) or {})
        if entry.get("next_trigger_time") == planned_trigger:
            entry.pop("next_trigger_time", None)
            entry.pop("auto_trigger_at", None)
    return _update
