"""FastAPI web admin panel — 7-section dashboard.

Sections:
  1. 数据总览 (dashboard): system + framework stats, bot list, LLM token usage
  2. 配置文件 (config): visual editing of global + per-bot configs
  3. 模型配置 (models): provider / api key / model editing
  4. 插件管理 (plugins): enable/disable + plugin info
  5. 对话数据 (contexts): browse/edit sessions & messages
  6. 实时日志 (logs): SSE stream with level filtering
  7. 系统设置 (settings): password change, service restart
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import platform
import re
import secrets
import shutil
import socket
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, AsyncGenerator

from mohobot.context_route import (
    iter_context_chats,
    validate_context_route,
    validate_session_id,
)
from mohobot.interceptors.plugin_system import (
    PluginNamespaceConflict,
    PluginNotFound,
    PluginSystemRetired,
)
from mohobot.plugin_market.journal import MarketRecoveryError
from mohobot.plugin_market.service import MarketSourceChanged
from mohobot.plugins.installer import InstallError
from mohobot.services.keyword_editor import (
    KeywordReplyConflictError,
    KeywordReplyEditorError,
    build_keyword_reply_editor,
    validate_keyword_reply_request,
)
from mohobot.services.keyword_runtime import (
    build_keyword_reply_runtime,
    validate_keyword_reply_activation,
)


async def _settle_data_task(task: asyncio.Task, *, cancel_on_request: bool = False):
    """Keep maintenance resources alive until a worker/transaction has settled.

    A request may cancel its async transaction once so it can compensate. Threads
    cannot be cancelled; drain them before propagating cancellation. Further
    request cancellations must never interrupt that drain or compensation.
    """
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cancel_on_request:
            task.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                # A failed compensation must remain observable even when the
                # client has already cancelled its request.
                raise error
        raise


async def _data_thread(function, *args):
    task = asyncio.create_task(asyncio.to_thread(function, *args),
                               name=f"panel-data:{function.__name__}")
    return await _settle_data_task(task)


def _valid_usage_range(range_key: str) -> bool:
    """用量统计范围校验: Nh(近N小时) / today / 7d / 30d / 自定义 Nd(近N天, 1-3650)。"""
    if range_key in ("today", "7d", "30d"):
        return True
    return bool(re.fullmatch(r"\d{1,4}[dh]", str(range_key)))

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from loguru import logger
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.background import BackgroundTask

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False


# ── Request Models ────────────────────────────────────────────


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    old_password: str
    new_password: str


class ConfigUpdateRequest(BaseModel):
    data: dict[str, Any]


class BotConfigUpdateRequest(BaseModel):
    data: dict[str, Any]
    keyword_reply_entries: Any = None
    keyword_reply_baseline: Any = None
    keyword_reply_activation: Any = None


class PersonaWriteRequest(BaseModel):
    name: str
    content: str

    class Config:
        extra = "forbid"  # 编号由服务自动分配，禁止客户端写入。


class PluginToggleRequest(BaseModel):
    name: str
    enabled: bool


class PluginMarketInstallRequest(BaseModel):
    plugin_id: str
    source_id: str = "official"
    source_generation: str | None = None


class PluginSourceRequest(BaseModel):
    id: str
    name: str
    url: str


class SessionCreateRequest(BaseModel):
    name: str = "新会话"


class MessageUpdateRequest(BaseModel):
    index: int
    content: str
    role: str | None = None


def _remove_file_background(path: str):
    """FileResponse 下载完成后删除临时文件。"""
    def _cleanup() -> None:
        try:
            os.remove(path)
        except OSError:
            pass
    return _cleanup


# ── Web Panel App ─────────────────────────────────────────────


class WebPanel:
    """FastAPI-based web admin panel with 11 dashboard sections."""

    _SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
    _MASK = "********"

    @staticmethod
    def _hash_password(password: str) -> str:
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()
        return f"pbkdf2_sha256${salt}${digest}"

    @staticmethod
    def _verify_password(password: str, stored: str) -> bool:
        try:
            method, salt, expected = stored.split("$", 2)
            if method != "pbkdf2_sha256":
                return False
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()
            return hmac.compare_digest(actual, expected)
        except (TypeError, ValueError):
            return False

    @classmethod
    def _safe_id(cls, value: str, label: str = "参数") -> str:
        if not cls._SAFE_ID.fullmatch(value):
            raise HTTPException(status_code=400, detail=f"{label} 无效")
        return value

    @classmethod
    def _mask_secret(cls, value: Any) -> str:
        return cls._MASK if value else ""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9090,
        username: str = "admin",
        password_hash: str = "",
        data_dir: str = "./data",
        config_path: str = "./config/global.yaml",
        bot_manager=None,
        context_manager=None,
        llm_service=None,
        plugin_system=None,
        ban_store=None,
        ban_filter=None,
        restart_callback=None,
        emotion_manager=None,
        tts_service=None,
        knowledge_service=None,
        config_update_callback=None,
        persona_service=None,
        persona_ab_service=None,
        news_service=None,
        history_barrier=None,
        plugin_market=None,
        usage_recorder=None,
        keyword_runtime=None,
    ):
        self._keyword_runtime = keyword_runtime
        self._usage_recorder = usage_recorder
        self._persona_ab = persona_ab_service
        self._news_service = news_service
        self._history_barrier = history_barrier
        self._host = host
        self._port = port
        self._username = username
        # Resolve the current persisted configuration when available.  A panel
        # must never silently fall back to the historical admin/admin login.
        if not password_hash:
            try:
                from mohobot.models.config import GlobalConfig
                password_hash = GlobalConfig.load(config_path).web_panel.password_hash
            except Exception:
                password_hash = ""
        env_password = os.environ.get("MOHOBOT_WEB_PASSWORD", "")
        self._password_hash = password_hash
        self._data_dir = Path(data_dir)
        if env_password and not self._password_hash:
            self._password_hash = self._hash_password(env_password)
            try:
                from mohobot.models.config import GlobalConfig
                cfg = GlobalConfig.load(config_path)
                cfg.web_panel.password_hash = self._password_hash
                cfg.save(config_path)
            except Exception as exc:
                logger.error(f"Could not persist MOHOBOT_WEB_PASSWORD hash: {exc}")
                raise
        if not self._password_hash:
            raise ValueError("WebPanel requires web_panel.password_hash or MOHOBOT_WEB_PASSWORD")
        self._config_path = Path(config_path)
        self._bot_manager = bot_manager
        self._audit = None
        self._context_manager = context_manager
        self._llm_service = llm_service
        self._plugin_system = plugin_system
        self._plugin_market = plugin_market
        self._ban_store = ban_store
        self._ban_filter = ban_filter
        self._restart_callback = restart_callback
        self._emotion_manager = emotion_manager
        self._tts_service = tts_service
        self._knowledge_service = knowledge_service
        self._config_update_callback = config_update_callback
        self._persona_service = persona_service

        self._app = FastAPI(title="Mohobot Web Panel")
        self._log_queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=1000)
        self._active_sse_connections: set[asyncio.Queue] = set()
        self._tokens: dict[str, float] = {}
        self._sse_tickets: dict[str, float] = {}
        self._token_expiry = 3600  # 1 hour
        self._start_time = time.time()
        # 登录防爆破: 全局串行化 + 每次尝试固定 0.5s 硬延迟
        self._login_lock = asyncio.Lock()
        # 数据管理(备份/恢复/清理)互斥: 同一时刻只允许一个维护操作,
        # 快照与替换不能与另一个维护窗口交错(issue #126)。
        self._data_maintenance_lock = asyncio.Lock()
        # framework 统计: history 目录百万行级, 全量逐行计数约 14s。
        # 改为文件级增量 —— 记录每个 history 文件的 (size, mtime, 行数),
        # 只重新计数发生变化的文件; 基线落盘 data/stats/history_counts.json,
        # 进程重启后免全量扫描。请求侧加 5s 节流 + 并发锁。
        self._fw_stats_lock = asyncio.Lock()
        self._fw_stats_cache: tuple[float, dict] | None = None
        self._fw_file_state: dict[str, dict] = {}
        self._fw_baseline_loaded = False
        from mohobot.services.audit import AuditLogger
        self._audit = AuditLogger(str(self._data_dir))
        self._setup_routes()

        # Forward loguru messages to SSE subscribers (best-effort)
        self._install_log_sink()

    def _get_usage_health(self) -> dict[str, Any]:
        if self._usage_recorder is None:
            return {"status": "not_configured", "scope": "process"}
        return self._usage_recorder.health_snapshot()

    async def _sync_runtime_config(self, config) -> None:
        if self._config_update_callback is not None:
            await self._config_update_callback(config)
        elif self._llm_service is not None:
            sync = getattr(self._llm_service, "sync_config", None)
            if sync is not None:
                await sync(config)

    # ── Log forwarding to SSE ─────────────────────────────────

    def _install_log_sink(self) -> None:
        """Sink loguru records and broadcast them to all active SSE connections."""
        from loguru import logger as lg

        def _sink(message) -> None:
            record = message.record
            from mohobot.utils.time_utils import to_utc8
            entry = {
                "time": to_utc8(record["time"]).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record["level"].name,
                "message": record["message"],
            }
            # Broadcast to every connected SSE queue (best-effort, drop if full)
            for q in list(self._active_sse_connections):
                try:
                    if q.full():
                        q.get_nowait()
                    q.put_nowait(entry)
                except Exception:
                    pass

        # NOTE: no format= here — with format set, loguru passes the formatted
        # STRING to the sink instead of the Message object, breaking .record
        self._sink_id = lg.add(_sink, level="DEBUG", enqueue=False)

    # ── Routes ────────────────────────────────────────────────

    def _setup_routes(self) -> None:
        app = self._app

        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://127.0.0.1", "http://localhost"],
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )

        # ── Auth helpers ──────────────────────────────────────

        async def _verify_token(request: Request) -> bool:
            # Expired entries are removed opportunistically on every auth check.
            now = time.time()
            for token, expiry in list(self._tokens.items()):
                if expiry <= now:
                    self._tokens.pop(token, None)
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return False
            token = auth[7:]
            expiry = self._tokens.get(token, 0)
            # token 有效性 = 进程内字典命中 + 未过期。(旧代码此处还有一个
            # compare_digest(token, token) 的自我比较恒真空操作, 已移除。)
            return bool(expiry > now)

        async def _require_auth(request: Request):
            if not await _verify_token(request):
                raise HTTPException(status_code=401, detail="Unauthorized")

        async def _audit(request: Request, action: str, target: str = "", details: Any = None, success: bool = True):
            from mohobot.services.audit import AuditLogger
            audit_logger = AuditLogger(str(self._data_dir))
            try:
                await audit_logger.write(actor=self._username, action=action, target=target,
                                         success=success, details=details,
                                         remote=request.client.host if request.client else "")
            except Exception as exc:
                logger.warning(f"Web panel audit write failed: {exc}")
            finally:
                await audit_logger.close()

        # ── Auth ──────────────────────────────────────────────

        @app.middleware("http")
        async def audit_mutations(request: Request, call_next):
            response = await call_next(request)
            if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path not in {"/api/login"}:
                # 人设审计仅记录方法、路径与结果；即使 query 放正文也不保存。
                details = {} if request.url.path.startswith("/api/personas") else {
                    k: v for k, v in request.query_params.items()
                    if k.lower() not in {"token", "password", "persona", "content"}
                }
                from mohobot.services.audit import AuditLogger
                audit_logger = AuditLogger(str(self._data_dir))
                try:
                    await audit_logger.write(
                        actor=self._username, action=f"{request.method} {request.url.path}",
                        target=request.url.path, success=response.status_code < 400,
                        details=details, remote=request.client.host if request.client else "",
                    )
                except Exception as exc:
                    logger.warning(f"Web panel audit write failed: {exc}")
                finally:
                    await audit_logger.close()
            return response

        @app.middleware("http")
        async def authenticate_api(request: Request, call_next):
            if (request.url.path.startswith("/api/")
                    and request.url.path not in {"/api/login", "/api/logs/stream"}
                    and request.method != "OPTIONS"):
                if not await _verify_token(request):
                    return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            return await call_next(request)

        @app.post("/api/login")
        async def login(req: LoginRequest):
            # 串行化 + 无条件 0.5s 硬延迟: 防并发爆破, 且无论成败登录耗时恒定
            # (不给攻击者"密码对不对"的计时侧信道), 与审核面板 review/ 同款
            async with self._login_lock:
                await asyncio.sleep(0.5)
                if req.username != self._username:
                    logger.warning(f"Web panel: 登录失败(用户名不存在): {req.username!r}")
                    raise HTTPException(status_code=401, detail="用户名或密码错误")
                if not self._password_hash or not self._verify_password(req.password, self._password_hash):
                    logger.warning(f"Web panel: 登录失败(密码错误): {req.username!r}")
                    raise HTTPException(status_code=401, detail="用户名或密码错误")

                token = os.urandom(32).hex()
                self._tokens[token] = time.time() + self._token_expiry
                logger.info(f"Web panel: 登录成功: {req.username}")
                return {"token": token, "username": self._username}

        @app.post("/api/logout")
        async def logout(request: Request):
            await _require_auth(request)
            auth = request.headers.get("Authorization", "")
            self._tokens.pop(auth[7:], None)
            return {"status": "ok"}

        # ── 1. Dashboard (数据总览) ──────────────────────────

        @app.get("/api/dashboard")
        async def dashboard(request: Request):
            await _require_auth(request)

            # 四项统计并行取: 各自独立耗时(增量扫描/CPU采样等), 串行会叠加
            system, framework, bots, usage = await asyncio.gather(
                self._get_system_stats(),
                self._get_framework_stats(),
                self._get_bot_list(),
                self._get_llm_usage(),
            )

            return {
                "system": system,
                "framework": framework,
                "bots": bots,
                "llm_usage": usage,
                "usage_health": self._get_usage_health(),
            }

        @app.get("/api/usage/sessions")
        async def usage_sessions(request: Request, range: str = "today"):
            """按聊天会话聚合的 token 用量(今日/近7天/近30天/自定义 Nd=近N天)。"""
            await _require_auth(request)
            if not _valid_usage_range(range):
                range = "today"
            result = {"range": range, "totals": {}, "sessions": []}
            if self._llm_service is not None:
                try:
                    result = await self._llm_service.get_session_usage_stats(range)
                except Exception as e:
                    logger.error(f"Failed to get session usage: {e}")
            return {**result, "usage_health": self._get_usage_health()}

        @app.get("/api/usage/users")
        async def usage_users(request: Request, range: str = "today"):
            """按发起对话的用户聚合(群/私聊、跨 bot 合并; 无用户身份归未知用户)。"""
            await _require_auth(request)
            if not _valid_usage_range(range):
                range = "today"
            result = {"range": range, "totals": {}, "users": []}
            if self._llm_service is not None:
                try:
                    result = await self._llm_service.get_user_usage_stats(range)
                except Exception as e:
                    logger.error(f"Failed to get user usage: {e}")
            return {**result, "usage_health": self._get_usage_health()}

        @app.get("/api/usage/modules")
        async def usage_modules(request: Request, range: str = "today"):
            """按用途(module)聚合: 每个 bot 在哪些地方调用多少。"""
            await _require_auth(request)
            if not _valid_usage_range(range):
                range = "today"
            result = {"range": range, "totals": {}, "bots": []}
            if self._llm_service is not None:
                try:
                    result = await self._llm_service.get_module_usage_stats(range)
                except Exception as e:
                    logger.error(f"Failed to get module usage: {e}")
            return {**result, "usage_health": self._get_usage_health()}

        # ── 2. Configuration (配置文件) ───────────────────────

        @app.get("/api/config")
        async def get_config(request: Request):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            result = cfg.to_dict()
            # server 段(WS 端口/监听地址/发送队列)为本机连接配置,
            # 不下发给 WebUI —— 只在本地 config 文件里读写。
            result.pop("server", None)
            result["web_panel"]["password_hash"] = self._mask_secret(cfg.web_panel.password_hash)
            for section in ("llm", "anysearch", "tts", "knowledge"):
                for key, value in list(result.get(section, {}).items()):
                    if any(marker in key.lower() for marker in ("key", "token", "secret", "password")):
                        result[section][key] = self._mask_secret(value)
            # providers 是列表, 上面的顶层 key 名匹配扫不到列表内部 →
            # 必须单独递归掩码, 否则 GET /api/config 会把每套提供商的 api_key
            # 明文下发给前端(独立审查发现的 P1)。
            llm_result = result.get("llm")
            if isinstance(llm_result, dict):
                for prov in (llm_result.get("providers") or []):
                    if isinstance(prov, dict) and prov.get("api_key"):
                        prov["api_key"] = self._mask_secret(prov["api_key"])
            return result

        @app.put("/api/config")
        async def update_config(request: Request, body: ConfigUpdateRequest):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            data = body.data

            # Apply nested updates safely
            # 注意: database / log_dir / data_dir / plugins_dir 属于
            # 服务端运行路径配置, 不允许在 WebUI 修改(改错会导致服务异常)。
            # server 段(WS 端口/监听地址/发送队列)同样只允许在本地 config
            # 文件里读写, WebUI 提交的任何 server 内容一律忽略。
            if "server" in data:
                logger.info("Web panel: ignored server section in config update (local-only)")
            if "web_panel" in data:
                for k, v in data["web_panel"].items():
                    if hasattr(cfg.web_panel, k) and k != "password_hash":
                        setattr(cfg.web_panel, k, v)
            if "interceptor" in data:
                for k, v in data["interceptor"].items():
                    if hasattr(cfg.interceptor, k):
                        setattr(cfg.interceptor, k, v)
            if "reply" in data:
                for k, v in data["reply"].items():
                    if hasattr(cfg.reply, k):
                        setattr(cfg.reply, k, v)
            if "ban" in data:
                ban_data = data["ban"] or {}
                if "enabled" in ban_data:
                    cfg.ban.enabled = bool(ban_data["enabled"])
            if "emotion" in data:
                emotion_data = data["emotion"] or {}
                for k, v in emotion_data.items():
                    if hasattr(cfg.emotion, k):
                        setattr(cfg.emotion, k, v)
            if "tts" in data:
                tts_data = data["tts"] or {}
                for k, v in tts_data.items():
                    if hasattr(cfg.tts, k):
                        setattr(cfg.tts, k, v)
            if "knowledge" in data:
                knowledge_data = data["knowledge"] or {}
                # source_dir/index_dir 为服务端运行路径, 仅本地配置文件可改
                # (与 database/data_dir 同策略); api_key 留空或掩码原样 → 保持原 key
                for k, v in knowledge_data.items():
                    if not hasattr(cfg.knowledge, k) or k in ("source_dir", "index_dir"):
                        continue
                    if k.endswith("api_key"):
                        sv = str(v or "")
                        if sv and sv != self._MASK:
                            setattr(cfg.knowledge, k, sv)
                        continue
                    setattr(cfg.knowledge, k, v)
            # 顶层 admins(封禁/插件命令共用管理员)
            if "admins" in data and isinstance(data["admins"], list):
                cfg.admins = [int(a) for a in data["admins"] if str(a).isdigit()]
            elif (
                isinstance(data.get("ban"), dict)
                and isinstance(data["ban"].get("admins"), list)
            ):
                # 兼容旧页面把 admins 提交到 ban 下的情况
                cfg.admins = [
                    int(a) for a in data["ban"]["admins"] if str(a).isdigit()
                ]
            for key in ("touch_replies",):
                if key in data:
                    setattr(cfg, key, data[key])
            # 用量统计排除模型(字符串列表, 去空白)
            if "usage_excluded_models" in data:
                cfg.usage_excluded_models = [
                    str(m).strip() for m in (data["usage_excluded_models"] or [])
                    if str(m).strip()
                ]
            if "snitch_admin_group" in data:
                try:
                    cfg.snitch_admin_group = int(data["snitch_admin_group"] or 0)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(
                        status_code=400, detail="snitch_admin_group 必须是整数"
                    ) from exc
            for key in ("context_summary_enabled", "context_trim_at_rounds",
                        "context_trim_remove_rounds",
                        "context_summary_age_hours",
                        "context_summary_sweep_enabled",
                        "context_summary_sweep_interval_minutes",
                        "context_summary_min_interval_hours",
                        "group_recent_msgs_count",
                        "ignore_auto_reply"):
                if key in data:
                    setattr(cfg, key, data[key])
            if "external_service_groups" in data:
                from mohobot.models.config import _int_list
                cfg.external_service_groups = _int_list(data["external_service_groups"])

            if "persona_ab" in data:
                from mohobot.models.config import PersonaABConfig
                if self._persona_ab is None:
                    raise HTTPException(status_code=503, detail="评估服务不可用")
                try:
                    cfg.persona_ab = PersonaABConfig.from_dict(data["persona_ab"])
                except (ValueError, TypeError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                async with self._persona_service.lock:
                    try:
                        self._persona_ab.validate_config(cfg.persona_ab)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc))
                    cfg.save(self._config_path)
                    await self._sync_runtime_config(cfg)
                    # Also works in standalone/mock panels without main's callback.
                    for key, value in cfg.persona_ab.to_dict().items():
                        setattr(self._persona_ab.config, key, value)
                    self._persona_service.invalidate_references()
            else:
                cfg.save(self._config_path)
                await self._sync_runtime_config(cfg)
            # 热同步上下文压缩配置(立即生效, 无需重启)
            if self._context_manager is not None:
                self._context_manager.set_trim_config(
                    enabled=cfg.context_summary_enabled,
                    at_rounds=cfg.context_trim_at_rounds,
                    remove_rounds=cfg.context_trim_remove_rounds,
                    age_hours=cfg.context_summary_age_hours,
                    sweep_enabled=cfg.context_summary_sweep_enabled,
                    sweep_interval_minutes=cfg.context_summary_sweep_interval_minutes,
                    min_interval_hours=cfg.context_summary_min_interval_hours,
                )
            # 热同步封禁拦截器(启停/管理员即时生效, 无需重启)
            if self._ban_filter is not None:
                self._ban_filter.sync_config(
                    enabled=cfg.ban.enabled, admins=cfg.admins,
                )
            # 热同步插件管理员(关系插件等命令权限)
            if self._plugin_system is not None:
                self._plugin_system.set_admin_ids(list(cfg.admins))
            # 热同步情感系统阈值(启停开关在启动时读取, 需重启)
            if self._emotion_manager is not None:
                try:
                    self._emotion_manager.sync_config(cfg.emotion)
                    self._emotion_manager.set_admin_ids(list(cfg.admins))
                except Exception as e:
                    logger.debug(f"情感配置热同步失败: {e}")
            logger.info(f"Web panel: global config updated ({list(data.keys())})")
            return {"status": "ok"}

        @app.get("/api/bots")
        async def list_bots(request: Request):
            await _require_auth(request)

            # Scan data/bots/*/config.json — returns ALL configured bots
            # (online or not), with qq + nickname from their config.
            bots = []
            online_ids = set()
            if self._bot_manager:
                online_ids = {inst.bot_id for inst in self._bot_manager.all_bots}
                for cfg in self._bot_manager.list_bot_configs():
                    bots.append({
                        "bot_id": cfg.bot_id,
                        "qq": cfg.qq,
                        "nickname": cfg.nickname,
                        "online": cfg.bot_id in online_ids,
                        "enabled": cfg.enabled,
                        "bound": bool(cfg.qq),
                    })
            return {
                "bots": bots,
                "unbound": self._get_unbound_list(),
            }

        @app.post("/api/bots")
        async def create_bot(request: Request, body: BotConfigUpdateRequest):
            """面板手动创建新 bot(可选绑定 QQ)。"""
            await _require_auth(request)
            if not self._bot_manager:
                raise HTTPException(status_code=500, detail="Bot 管理器不可用")
            data = body.data or {}
            nickname = str(data.get("nickname", "") or "")
            qq = int(data.get("qq", 0) or 0)
            cfg = self._bot_manager.create_bot(nickname=nickname, qq=qq)
            if self._persona_service is not None:
                self._persona_service.invalidate_references()
            logger.info(f"Web panel: bot created {cfg.bot_id}")
            return {"status": "ok", "bot_id": cfg.bot_id}

        @app.put("/api/bots/{bot_id}/bind")
        async def bind_bot_qq(bot_id: str, request: Request, body: ConfigUpdateRequest):
            """把 QQ 绑定到 bot(QQ 唯一绑定, 自动解绑其他 bot)。"""
            await _require_auth(request)
            if not self._bot_manager:
                raise HTTPException(status_code=500, detail="Bot 管理器不可用")
            bot_id = self._safe_id(bot_id, "bot_id")
            qq = int((body.data or {}).get("qq", 0) or 0)
            if not qq:
                raise HTTPException(status_code=400, detail="QQ 不能为空")
            ok = self._bot_manager.bind_qq(bot_id, qq)
            if not ok:
                raise HTTPException(status_code=404, detail=f"Bot 不存在: {bot_id}")
            logger.info(f"Web panel: {bot_id} 绑定 QQ {qq}")
            return {"status": "ok", "bot_id": bot_id, "qq": qq}

        @app.post("/api/bots/{bot_id}/unbind")
        async def unbind_bot_qq(bot_id: str, request: Request):
            await _require_auth(request)
            bot_id = self._safe_id(bot_id, "bot_id")
            if not self._bot_manager:
                raise HTTPException(status_code=500, detail="Bot 管理器不可用")
            ok = self._bot_manager.unbind_qq(bot_id)
            if not ok:
                raise HTTPException(status_code=404, detail=f"Bot 不存在: {bot_id}")
            logger.info(f"Web panel: {bot_id} 解绑 QQ")
            return {"status": "ok", "bot_id": bot_id}

        @app.get("/api/bots/{bot_id}/config")
        async def get_bot_config(bot_id: str, request: Request):
            await _require_auth(request)
            from mohobot.file_store import _get_lock
            from mohobot.models.config import BotConfig
            bot_id = self._safe_id(bot_id, "bot_id")
            config_path = self._data_dir / "bots" / bot_id / "config.json"
            async with _get_lock(str(config_path.absolute())):
                try:
                    if not config_path.is_file():
                        raise HTTPException(status_code=404, detail="Bot 不存在")
                    cfg = BotConfig.load(config_path)
                    raw = json.loads(config_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning(
                        "Web panel: bot {} config load failed ({})",
                        bot_id, type(exc).__name__,
                    )
                    raise HTTPException(status_code=503, detail={
                        "message": "Bot 配置加载失败，请检查配置文件后重试",
                        "field": "config",
                    }) from exc
                if cfg.bot_id != bot_id:
                    raise HTTPException(status_code=400, detail="Bot 配置身份不一致")
                result = cfg.to_dict()
                result["keyword_reply_editor"] = build_keyword_reply_editor(
                    bot_id,
                    cfg.keyword_replies,
                    supported=self._persona_service is not None,
                )
                stored_enabled = raw.get("keyword_replies_enabled", False)
                if self._keyword_runtime is not None and self._persona_service is not None:
                    result["keyword_reply_runtime"] = self._keyword_runtime.view(bot_id, cfg, stored_enabled)
                else:
                    result["keyword_reply_runtime"] = build_keyword_reply_runtime(bot_id, cfg, stored_enabled)
            return result

        @app.put("/api/bots/{bot_id}/config")
        async def update_bot_config(bot_id: str, request: Request, body: BotConfigUpdateRequest):
            await _require_auth(request)
            from mohobot.models.config import BotConfig
            from mohobot.persona_service import BotConfigNotFoundError
            bot_id = self._safe_id(bot_id, "bot_id")
            if "llm_primary_only" in body.data and type(body.data["llm_primary_only"]) is not bool:
                raise HTTPException(status_code=400, detail="llm_primary_only 必须是布尔值")
            sent_fields = body.model_fields_set
            keyword_editor_requested = bool(
                sent_fields & {"keyword_reply_entries", "keyword_reply_baseline"}
            )
            activation_requested = "keyword_reply_activation" in sent_fields
            try:
                if "keyword_replies_enabled" in body.data:
                    raise KeywordReplyEditorError("请通过显式启用协议修改关键词开关", "keyword_reply_activation")
                if activation_requested:
                    validate_keyword_reply_activation(body.keyword_reply_activation)
            except KeywordReplyEditorError as exc:
                raise HTTPException(status_code=400, detail=exc.detail) from exc
            if activation_requested and (self._keyword_runtime is None or self._persona_service is None):
                raise HTTPException(status_code=503, detail={
                    "message": "当前服务未接入关键词运行时，无法安全修改启用状态",
                    "field": "keyword_reply_activation",
                })
            if keyword_editor_requested:
                try:
                    for field in ("keyword_reply_entries", "keyword_reply_baseline"):
                        if field not in sent_fields:
                            raise KeywordReplyEditorError("关键词列表和基线必须同时提交", field)
                    if "keyword_replies" in body.data:
                        raise KeywordReplyEditorError(
                            "请勿同时提交旧版关键词配置", "keyword_reply_entries"
                        )
                    validate_keyword_reply_request(
                        body.keyword_reply_entries,
                        body.keyword_reply_baseline,
                    )
                except KeywordReplyEditorError as exc:
                    raise HTTPException(status_code=400, detail=exc.detail) from exc
                if self._persona_service is None:
                    raise HTTPException(status_code=503, detail={
                        "message": "共享 Bot 配置服务不可用，无法安全保存关键词",
                        "field": "keyword_reply_entries",
                    })

            if self._persona_service is not None:
                try:
                    if keyword_editor_requested or activation_requested:
                        options = {}
                        if keyword_editor_requested:
                            options.update(keyword_reply_entries=body.keyword_reply_entries,
                                           keyword_reply_baseline=body.keyword_reply_baseline)
                        if activation_requested:
                            options["keyword_reply_activation"] = body.keyword_reply_activation
                        saved = await self._persona_service.update_bot_config_with_snapshot(
                            bot_id, body.data, **options,
                        )
                        cfg = saved.config
                    else:
                        # Keep the legacy two-argument delegation contract.
                        await self._persona_service.update_bot_config(bot_id, body.data)
                except KeywordReplyConflictError as exc:
                    raise HTTPException(status_code=409, detail=exc.detail) from exc
                except KeywordReplyEditorError as exc:
                    raise HTTPException(status_code=400, detail=exc.detail) from exc
                except BotConfigNotFoundError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                logger.info(f"Web panel: bot {bot_id} config updated")
                if keyword_editor_requested or activation_requested:
                    result = {
                        "status": "ok",
                        "keyword_reply_editor": build_keyword_reply_editor(bot_id, cfg.keyword_replies),
                    }
                    # The runtime baseline covers the stored rules as well, so a
                    # rules-only save must return the refreshed baseline. The
                    # next activation request then compares against current data
                    # instead of a baseline the client already replaced.
                    if self._keyword_runtime is not None:
                        result["keyword_reply_runtime"] = self._keyword_runtime.view(
                            bot_id, cfg, saved.stored_keyword_replies_enabled,
                        )
                    else:
                        result["keyword_reply_runtime"] = build_keyword_reply_runtime(
                            bot_id, cfg, saved.stored_keyword_replies_enabled,
                        )
                    return result
                return {"status": "ok"}
            # 兼容未注入服务的旧调用；正式入口始终经共享服务写配置。
            config_path = self._data_dir / "bots" / bot_id / "config.json"
            cfg = BotConfig.load(config_path)
            if isinstance(cfg, BotConfig):
                if not cfg.bot_id:
                    raise HTTPException(status_code=404, detail="Bot 不存在")
                if cfg.bot_id != bot_id:
                    raise HTTPException(status_code=400, detail="Bot 配置身份不一致")
            data = body.data
            allowed = set(BotConfig.__dataclass_fields__) - {
                "bot_id", "persona", "keyword_replies_enabled",
            }
            for key, value in data.items():
                if key in allowed:
                    setattr(cfg, key, value)
            if isinstance(cfg, BotConfig):
                cfg.save(config_path, preserve_keyword_replies_enabled=True)
            else:
                # Keep compatibility with lightweight legacy test doubles/callers.
                cfg.save(config_path)

            # Apply to live instance if connected
            if self._bot_manager:
                inst = self._bot_manager.get(bot_id)
                if inst:
                    inst.config = cfg

            logger.info(f"Web panel: bot {bot_id} config updated")
            return {"status": "ok"}

        @app.get("/api/persona-ab")
        async def persona_ab_report(request: Request, bot_id: str = "", version_hash: str = "", page: int = 1, page_size: int = 20):
            await _require_auth(request)
            if self._persona_ab is None:
                raise HTTPException(status_code=503, detail="评估服务不可用")
            return await self._persona_ab.report(bot_id=bot_id, version_hash=version_hash, page=max(1, page), page_size=page_size)

        @app.get("/api/persona-ab/export")
        async def persona_ab_export(request: Request, bot_id: str = "", version_hash: str = ""):
            await _require_auth(request)
            if self._persona_ab is None:
                raise HTTPException(status_code=503, detail="评估服务不可用")
            from fastapi.responses import JSONResponse
            return JSONResponse(await self._persona_ab.report(bot_id=bot_id, version_hash=version_hash, export=True),
                headers={"Content-Disposition": 'attachment; filename="persona-ab.json"'})

        # ── News (REQ-6) ──────────────────────────────────────

        def _news():
            if self._news_service is None:
                raise HTTPException(status_code=503, detail="新闻库未启用或未装配")
            return self._news_service

        def _news_or_none():
            """读接口用: 未装配/未启用时返回 None, 由调用方给出 enabled=false。"""
            return self._news_service

        @app.get("/api/news/pending")
        async def news_pending(request: Request, limit: int = 50):
            await _require_auth(request)
            svc = _news_or_none()
            if svc is None or not svc.enabled:
                return {"enabled": False, "items": []}
            return {"enabled": True, "items": await svc.list_pending(limit=max(1, min(limit, 200)))}

        @app.get("/api/news/approved")
        async def news_approved(request: Request, limit: int = 20):
            await _require_auth(request)
            svc = _news_or_none()
            if svc is None or not svc.enabled:
                return {"enabled": False, "items": []}
            items = await svc.recent_news(limit=max(1, min(limit, 200)))
            return {"enabled": True, "items": [i.to_dict() for i in items]}

        @app.get("/api/news/stats")
        async def news_stats(request: Request):
            await _require_auth(request)
            svc = _news_or_none()
            if svc is None or not svc.enabled:
                return {"enabled": False, "counts": {}}
            return {"enabled": True, "counts": await svc.stats()}

        @app.post("/api/news/submit")
        async def news_submit(request: Request):
            """手动新增一条待审新闻(管理员补录)。"""
            await _require_auth(request)
            body = await request.json()
            title = str(body.get("title") or "").strip()
            if not title:
                raise HTTPException(status_code=400, detail="标题不能为空")
            svc = _news()
            try:
                item = await svc.submit(
                    title,
                    content=str(body.get("content") or ""),
                    source=str(body.get("source") or "manual"),
                    url=str(body.get("url") or ""),
                    author_name=str(body.get("author_name") or ""),
                    tags=[str(t) for t in (body.get("tags") or []) if str(t).strip()],
                    published_at=float(body.get("published_at") or 0.0),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            await _audit(request, "news_submit", title, {"id": item.id})
            return {"status": "ok", "id": item.id, "review": "pending"}

        @app.post("/api/news/review")
        async def news_review(request: Request):
            """批量审核: {"ids": [...], "approve": true|false}。"""
            await _require_auth(request)
            body = await request.json()
            raw_ids = body.get("ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                raise HTTPException(status_code=400, detail="缺少 ids")
            approve = bool(body.get("approve", True))
            svc = _news()
            changed = 0
            failed: list[str] = []
            for item_id in raw_ids:
                item_id = str(item_id or "").strip()
                if not item_id:
                    continue
                ok = await (svc.approve(item_id, reviewer=self._username) if approve
                            else svc.reject(item_id, reviewer=self._username))
                if ok:
                    changed += 1
                else:
                    failed.append(item_id)
            await _audit(request, "news_approve" if approve else "news_reject",
                         ",".join(str(i) for i in raw_ids), {"changed": changed})
            return {"status": "ok", "changed": changed, "failed": failed}

        @app.delete("/api/news/{item_id}")
        async def news_delete(item_id: str, request: Request):
            await _require_auth(request)
            svc = _news()
            ok = await svc.delete(item_id)
            if not ok:
                raise HTTPException(status_code=404, detail="条目不存在")
            await _audit(request, "news_delete", item_id)
            return {"status": "ok"}

        # ── Shared persona presets ──────────────────────────

        def _persona_service():
            if self._persona_service is None:
                raise HTTPException(status_code=503, detail="人设服务不可用")
            return self._persona_service

        async def _existing_persona(persona_id: str):
            persona_id = self._safe_id(persona_id, "persona_id")
            service = _persona_service()
            item = service.get_persona(persona_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"人设不存在: {persona_id}")
            return item

        def _persona_input(body: PersonaWriteRequest):
            if not body.name.strip() or not body.content.strip():
                raise HTTPException(status_code=400, detail="名称和正文不能为空")
            return body.name.strip(), body.content

        @app.get("/api/personas")
        async def list_personas(request: Request):
            await _require_auth(request)
            try:
                return await _persona_service().list_personas()
            except ValueError as exc:
                raise HTTPException(status_code=503, detail=f"人设引用暂不可统计，人设选项仍可使用: {exc}")

        # 固定路径必须位于 /{persona_id} 之前；下拉只读缓存，不扫描引用。
        @app.get("/api/personas/options")
        async def persona_options(request: Request):
            await _require_auth(request)
            try:
                return await _persona_service().list_persona_options()
            except ValueError as exc:
                raise HTTPException(status_code=503, detail=f"人设选项暂不可用: {exc}")

        @app.post("/api/personas")
        async def create_persona(request: Request, body: PersonaWriteRequest):
            await _require_auth(request)
            name, content = _persona_input(body)
            try:
                return await _persona_service().create_persona(name, content)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        @app.get("/api/personas/{persona_id}")
        async def get_persona(persona_id: str, request: Request):
            await _require_auth(request)
            return await _existing_persona(persona_id)

        @app.get("/api/personas/{persona_id}/references")
        async def persona_references(persona_id: str, request: Request):
            await _require_auth(request)
            await _existing_persona(persona_id)
            try:
                return {"references": await _persona_service().list_references(persona_id)}
            except ValueError as exc:
                raise HTTPException(status_code=503, detail=f"人设引用暂不可统计: {exc}")

        @app.put("/api/personas/{persona_id}")
        async def update_persona(persona_id: str, request: Request, body: PersonaWriteRequest):
            await _require_auth(request)
            await _existing_persona(persona_id)
            name, content = _persona_input(body)
            try:
                return await _persona_service().update_persona(persona_id, name, content)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        @app.delete("/api/personas/{persona_id}")
        async def delete_persona(persona_id: str, request: Request):
            await _require_auth(request)
            await _existing_persona(persona_id)
            service = _persona_service()
            if persona_id == "persona_001":
                return JSONResponse(status_code=409, content={
                    "detail": "默认人设 persona_001 不可删除",
                    "references": await service.list_references(persona_id),
                })
            try:
                await service.delete_persona(persona_id)
            except Exception as exc:
                # 保留服务原子删除检查；无需导入尚未加载的人设异常类。
                if hasattr(exc, "references"):
                    return JSONResponse(status_code=409, content={
                        "detail": "人设仍被引用，解除以下引用后才能删除",
                        "references": exc.references,
                    })
                if isinstance(exc, ValueError):
                    raise HTTPException(status_code=400, detail=str(exc))
                raise
            return {"status": "ok"}

        # ── 2.9 多提供商(providers) ──────────────────────────

        @app.get("/api/providers")
        async def get_providers(request: Request):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            items = []
            for prov in (cfg.llm.providers or []):
                item = dict(prov)
                item["api_key"] = self._mask_secret(str(prov.get("api_key") or ""))
                items.append(item)
            return {
                "providers": items,
                "chat_provider": cfg.llm.chat_provider,
                "vision_provider": cfg.llm.vision_provider,
                "emotion_provider": cfg.llm.emotion_provider,
                "fallback": cfg.llm.fallback.to_dict(),
            }

        @app.put("/api/providers")
        async def update_providers(request: Request, body: ConfigUpdateRequest):
            await _require_auth(request)
            from mohobot.models.config import (
                GlobalConfig, _normalize_providers, _normalize_llm_fallback,
                _normalize_llm_fallback_scenarios, validate_llm_fallback_references,
            )
            cfg = GlobalConfig.load(self._config_path)
            data = body.data or {}
            check_references = "providers" in data
            if "fallback" in data:
                incoming = data["fallback"]
                if not isinstance(incoming, dict):
                    raise HTTPException(status_code=400, detail="fallback 必须是对象")
                current = cfg.llm.fallback.to_dict()
                if "scenarios" in incoming:
                    try:
                        current["scenarios"] = _normalize_llm_fallback_scenarios(incoming["scenarios"], strict=True)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    check_references = True
                if "enabled" in incoming:
                    enabled = incoming["enabled"]
                    if type(enabled) is not bool:
                        raise HTTPException(
                            status_code=400,
                            detail="fallback.enabled 必须是布尔值",
                        )
                    current["enabled"] = enabled
                if "cooldown_seconds" in incoming:
                    cooldown = incoming["cooldown_seconds"]
                    if type(cooldown) is not int or not 0 <= cooldown <= 86400:
                        raise HTTPException(
                            status_code=400,
                            detail="fallback.cooldown_seconds 必须是 0–86400 的整数",
                        )
                    current["cooldown_seconds"] = cooldown
                cfg.llm.fallback = _normalize_llm_fallback(current)
            if "providers" in data:
                incoming = data.get("providers")
                if not isinstance(incoming, list):
                    raise HTTPException(status_code=400, detail="providers 必须是数组")
                # 掩码值表示"未修改", 用磁盘上的原 key 回填
                current = {str(p.get("id") or ""): p for p in (cfg.llm.providers or [])}
                merged = []
                for item in incoming:
                    if not isinstance(item, dict):
                        continue
                    item = dict(item)
                    key = str(item.get("api_key") or "")
                    old = current.get(str(item.get("id") or "")) or {}
                    if key in ("", self._MASK):
                        item["api_key"] = str(old.get("api_key") or "")
                    # Legacy clients may omit models or send [] because their editor
                    # did not expose the catalogue; preserve those values. New panel
                    # payloads mark the field explicit so an intentional [] clears it.
                    if item.get("models_explicit") is not True and not item.get("models") and old.get("models"):
                        item["models"] = list(old.get("models") or [])
                    item.pop("models_explicit", None)
                    merged.append(item)
                cfg.llm.providers = _normalize_providers(merged)
            if check_references:
                try:
                    validate_llm_fallback_references(cfg.llm.fallback.scenarios, cfg.llm.providers)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            for role in ("chat", "vision", "emotion"):
                field = f"{role}_provider"
                if field in data:
                    setattr(cfg.llm, field, str(data.get(field) or "").strip())
            cfg.save(self._config_path)
            await self._sync_runtime_config(cfg)
            await _audit(request, "providers_update", "", {"count": len(cfg.llm.providers)})
            return {"status": "ok", "count": len(cfg.llm.providers)}

        # ── 3. Models (模型配置) ─────────────────────────────

        @app.get("/api/models")
        async def get_models(request: Request):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            return {
                "chat": {
                    "model": cfg.llm.chat_model,
                    "base_url": cfg.llm.chat_base_url,
                    "api_key": self._mask_secret(cfg.llm.chat_api_key),
                    "max_tokens": cfg.llm.chat_max_tokens,
                    "temperature": cfg.llm.chat_temperature,
                },
                "vision": {
                    "model": cfg.llm.vision_model,
                    "base_url": cfg.llm.vision_base_url,
                    "api_key": self._mask_secret(cfg.llm.vision_api_key),
                    "prompt": cfg.llm.vision_prompt,
                    "max_tokens": cfg.llm.vision_max_tokens,
                    "temperature": cfg.llm.vision_temperature,
                },
                "summarize": {
                    "temperature": cfg.llm.summarize_temperature,
                    "max_tokens": cfg.llm.summarize_max_tokens,
                },
                "emotion": {
                    "model": cfg.llm.emotion_model,
                    "base_url": cfg.llm.emotion_base_url,
                    "api_key": self._mask_secret(cfg.llm.emotion_api_key),
                    "temperature": cfg.llm.emotion_temperature,
                    "max_tokens": cfg.llm.emotion_max_tokens,
                },
                "models": list(cfg.llm.models),
            }

        @app.put("/api/models")
        async def update_models(request: Request, body: ConfigUpdateRequest):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            data = body.data

            if "chat" in data:
                for k, v in data["chat"].items():
                    if hasattr(cfg.llm, f"chat_{k}") and k != "api_key":
                        setattr(cfg.llm, f"chat_{k}", v)
                if "api_key" in data["chat"] and data["chat"]["api_key"] not in ("", self._MASK):
                    cfg.llm.chat_api_key = str(data["chat"]["api_key"])
            if "vision" in data:
                for k, v in data["vision"].items():
                    if hasattr(cfg.llm, f"vision_{k}") and k != "api_key":
                        setattr(cfg.llm, f"vision_{k}", v)
                    elif k == "prompt":
                        cfg.llm.vision_prompt = str(v or "")
                if "api_key" in data["vision"] and data["vision"]["api_key"] not in ("", self._MASK):
                    cfg.llm.vision_api_key = str(data["vision"]["api_key"])
            if "summarize" in data and isinstance(data["summarize"], dict):
                for k, v in data["summarize"].items():
                    if hasattr(cfg.llm, f"summarize_{k}"):
                        setattr(cfg.llm, f"summarize_{k}", v)
            if "emotion" in data and isinstance(data["emotion"], dict):
                for k, v in data["emotion"].items():
                    if hasattr(cfg.llm, f"emotion_{k}") and k != "api_key":
                        setattr(cfg.llm, f"emotion_{k}", v)
                if "api_key" in data["emotion"] and data["emotion"]["api_key"] not in ("", self._MASK):
                    cfg.llm.emotion_api_key = str(data["emotion"]["api_key"])
            if "models" in data and isinstance(data["models"], list):
                cfg.llm.models = [str(m).strip() for m in data["models"] if str(m).strip()]

            cfg.save(self._config_path)
            await self._sync_runtime_config(cfg)
            logger.info("Web panel: LLM model config updated")
            return {"status": "ok"}

        # ── 3.5 TTS 语音(MiniMax: 状态/配置) ────────────────

        @app.get("/api/tts/status")
        async def tts_status(request: Request):
            await _require_auth(request)
            if self._tts_service is None:
                return {
                    "tts_enabled": False, "configured": False,
                    "api_key_set": False, "voice_id_set": False,
                    "current": None,
                    "queued": 0, "queue_maxsize": 0, "stats": {},
                }
            return await self._tts_service.service_status()

        @app.get("/api/tts/config")
        async def get_tts_config(request: Request):
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            d = cfg.to_dict()["tts"]
            d["api_key"] = self._mask_secret(d.get("api_key", ""))
            return d

        @app.put("/api/tts/config")
        async def update_tts_config(request: Request, body: ConfigUpdateRequest):
            await _require_auth(request)
            import dataclasses as _dc

            from mohobot.models.config import GlobalConfig, TTSConfig
            cfg = GlobalConfig.load(self._config_path)
            data = body.data or {}

            def _coerce(value, f):
                """按字段类型轻量强转(脏值保持原值, 下次 load 兜底强转)。"""
                try:
                    if f.type == "bool":
                        return bool(value)
                    if f.type == "int":
                        return int(value)
                    if f.type == "float":
                        return float(value)
                    return str(value)
                except (TypeError, ValueError):
                    return getattr(cfg.tts, f.name)

            for f in _dc.fields(TTSConfig):
                if f.name not in data:
                    continue
                if f.name == "api_key":
                    # 留空或掩码原样 → 保持原 key(与 llm api_key 同模式)
                    v = str(data[f.name] or "")
                    if v and v != self._MASK:
                        cfg.tts.api_key = v
                    continue
                setattr(cfg.tts, f.name, _coerce(data[f.name], f))
            cfg.save(self._config_path)
            await self._sync_runtime_config(cfg)
            note = ""
            if self._tts_service is not None:
                # 原位热同步(与 main 持有的 GlobalConfig.tts 同一对象):
                # enabled/模型/音色/语速等立即生效; queue_maxsize 需重启
                self._tts_service.sync_config(cfg.tts)
                note = "已热同步(queue_maxsize 需重启生效)"
            logger.info(f"Web panel: TTS config updated ({[k for k in data if k != 'api_key']})")
            return {"status": "ok", "note": note}

        @app.post("/api/tts/test")
        async def tts_test(request: Request, body: ConfigUpdateRequest):
            """面板「测试合成」: 直调后端合成一段文本(绕过队列), 返回延迟与可播放音频。"""
            await _require_auth(request)
            if self._tts_service is None:
                raise HTTPException(status_code=400, detail="TTS 未启用(tts.enabled=false)")
            text = str((body.data or {}).get("text", "") or "").strip()
            if not text:
                raise HTTPException(status_code=400, detail="文本不能为空")
            if len(text) > 200:
                raise HTTPException(status_code=400, detail="测试文本限 200 字以内")
            try:
                result = await self._tts_service.test_synthesize(text)
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"测试合成异常: {e}")
            logger.info(
                f"Web panel: TTS test synth ok={result.get('ok')} "
                f"({result.get('latency_ms')}ms, {result.get('format')})"
            )
            return result

        # ── 3.6 知识库(虚拟歌手 RAG: 状态/重建/测试检索) ────

        @app.get("/api/knowledge/status")
        async def knowledge_status(request: Request):
            await _require_auth(request)
            if self._knowledge_service is None:
                return {
                    "enabled": False, "configured": False,
                    "ready": False, "indexing": False, "error": None,
                    "chunks": 0, "files": 0, "last_indexed_at": None,
                    "last_stats": None, "embedding_model": "", "rerank_model": "",
                    "rerank_enabled": False, "source_dir": "",
                }
            return await self._knowledge_service.service_status()

        @app.post("/api/knowledge/rebuild")
        async def knowledge_rebuild(request: Request):
            """强制全量重建索引(重嵌所有知识块)。"""
            await _require_auth(request)
            if self._knowledge_service is None:
                raise HTTPException(status_code=400, detail="知识库未启用(knowledge.enabled=false)")
            stats = await self._knowledge_service.reindex(force=True)
            if stats.get("error"):
                raise HTTPException(status_code=500, detail=f"重建失败: {stats['error']}")
            logger.info(f"Web panel: knowledge index rebuilt ({stats.get('chunks')} chunks)")
            return {"status": "ok", "stats": stats}

        @app.post("/api/knowledge/test_search")
        async def knowledge_test_search(request: Request, body: ConfigUpdateRequest):
            """面板「测试检索」: 直接跑一次语义检索, 返回命中块。"""
            await _require_auth(request)
            if self._knowledge_service is None:
                raise HTTPException(status_code=400, detail="知识库未启用(knowledge.enabled=false)")
            data = body.data or {}
            query = str(data.get("query", "") or "").strip()
            if not query:
                raise HTTPException(status_code=400, detail="查询不能为空")
            try:
                top_k = max(1, min(int(data.get("top_k", 5) or 5), 10))
            except (TypeError, ValueError):
                top_k = 5
            result = await self._knowledge_service.search(query, top_n=top_k)
            if result.get("error"):
                raise HTTPException(status_code=500, detail=result["error"])
            return result

        # ── 4. Plugins (插件管理) ────────────────────────────

        plugin_business_errors = (
            PluginNotFound, MarketRecoveryError, MarketSourceChanged,
            PluginNamespaceConflict, PluginSystemRetired, TimeoutError, InstallError, ValueError,
        )

        @app.get("/api/plugins")
        async def list_plugins(request: Request):
            await _require_auth(request)
            if not self._plugin_system:
                return []
            return self._plugin_system.list_plugins()

        @app.post("/api/plugins/toggle")
        async def toggle_plugin(request: Request, body: PluginToggleRequest):
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件系统未启用")
            try:
                updated = await self._plugin_system.set_enabled(body.name, body.enabled)
            except plugin_business_errors as exc:
                raise _plugin_write_error(exc) from exc
            if not updated:
                raise HTTPException(status_code=404, detail="插件不存在")
            logger.info(f"Web panel: plugin {body.name} {'enabled' if body.enabled else 'disabled'} (hot)")
            return {"status": "ok", "name": body.name, "enabled": body.enabled}

        @app.post("/api/plugins/reload")
        async def reload_plugins(request: Request):
            """热重载插件: 新增/修改/删除插件文件立即生效, 无需重启。"""
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=500, detail="插件系统未启用")
            try:
                count = await self._plugin_system.reload_plugins()
            except plugin_business_errors as exc:
                raise _plugin_write_error(exc) from exc
            logger.info(f"Web panel: plugins hot-reloaded ({count} active)")
            return {"status": "ok", "count": count, "plugins": self._plugin_system.list_plugins()}

        def _market_sources_payload():
            return [
                {"id": source.id, "name": source.name, "url": source.url, "official": source.official,
                 **self._plugin_market.source_status(source.id)}
                for source in self._plugin_market.sources
            ]

        @app.get("/api/plugins/market")
        async def list_market_plugins(request: Request, refresh: bool = False):
            await _require_auth(request)
            if not self._plugin_market:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            if refresh:
                await self._plugin_market.refresh()
            else:
                await self._plugin_market.ensure_indexes()
            entries = [
                {
                    "plugin_id": entry.plugin_id,
                    "author": entry.author,
                    "name": entry.name,
                    "display_name": entry.display_name,
                    "version": entry.version,
                    "description": entry.description,
                    "repo": entry.repo,
                    "sha256": entry.sha256,
                    "api_version": entry.api_version,
                    "license": entry.license,
                    "tags": list(entry.tags),
                    "source_id": entry.source_id,
                    "source_generation": entry.source_generation,
                }
                for entry in self._plugin_market.entries()
            ]
            return {"sources": _market_sources_payload(), "plugins": entries}

        @app.post("/api/plugins/market/refresh")
        async def refresh_market_plugins(request: Request):
            await _require_auth(request)
            if not self._plugin_market:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            await self._plugin_market.refresh()
            return {"status": "ok", "count": len(self._plugin_market.entries()),
                    "sources": _market_sources_payload()}

        def _plugin_write_error(
            exc: Exception, *, unexpected_detail: str | None = None,
        ) -> HTTPException:
            if isinstance(exc, HTTPException):
                return exc
            if isinstance(exc, PluginNotFound):
                status = 404
            elif isinstance(exc, (
                MarketRecoveryError, MarketSourceChanged,
                PluginNamespaceConflict, PluginSystemRetired, TimeoutError,
            )):
                # 事务待恢复/系统关闭/排空超时是可重试状态, 用 409 而非 500 (#172/#176 审查 P3)。
                status = 409
            elif isinstance(exc, (InstallError, ValueError)):
                status = 400
            else:
                status = 500
            detail = unexpected_detail if status == 500 and unexpected_detail is not None else str(exc)
            return HTTPException(status_code=status, detail=detail)

        async def _audit_plugin_action(request, action, target, *, success, details) -> bool:
            """Best-effort domain audit: I/O failure must not change the business result."""
            try:
                await self._audit.write(
                    actor=self._username, action=action, target=target, success=success,
                    details=details, remote=request.client.host if request.client else "",
                )
            except Exception as exc:
                logger.warning(f"Plugin audit write failed: {exc}")
                return False
            return True

        async def _market_replace(request: Request, body: PluginMarketInstallRequest, *, update: bool):
            await _require_auth(request)
            if not self._plugin_market or not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            action = "plugin_market_update" if update else "plugin_market_install"
            operation = self._plugin_market.update if update else self._plugin_market.install
            try:
                name, destination, result = await operation(
                    body.plugin_id, source_id=body.source_id, source_generation=body.source_generation,
                    plugin_system=self._plugin_system,
                )
            except Exception as exc:
                await _audit_plugin_action(request, action, body.plugin_id, success=False, details={"error": str(exc)})
                raise _plugin_write_error(exc) from exc
            audited = await _audit_plugin_action(
                request, action, name, success=True, details={"plugin_id": body.plugin_id, **result},
            )
            payload = {"status": "ok", "name": name, "path": str(destination), **result}
            if not audited:
                payload["audit"] = "not_written"
            return payload

        @app.post("/api/plugins/market/install")
        async def install_market_plugin(request: Request, body: PluginMarketInstallRequest):
            return await _market_replace(request, body, update=False)

        @app.post("/api/plugins/market/update")
        async def update_market_plugin(request: Request, body: PluginMarketInstallRequest):
            return await _market_replace(request, body, update=True)

        @app.post("/api/plugins/{name}/reload")
        async def reload_one_plugin(name: str, request: Request):
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件系统未启用")
            name = self._safe_id(name, "插件名")
            try:
                ok = await self._plugin_system.reload_plugin(name)
            except plugin_business_errors as exc:
                raise _plugin_write_error(exc) from exc
            if not ok:
                raise HTTPException(status_code=400, detail=f"插件 {name} 重载失败")
            return {"status": "ok", "name": name}

        @app.delete("/api/plugins/{name}")
        async def uninstall_plugin_route(
            name: str,
            request: Request,
            delete_config: bool = False,
            delete_data: bool = False,
        ):
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件系统未启用")
            name = self._safe_id(name, "插件名")
            try:
                if self._plugin_market is not None:
                    target, result = await self._plugin_market.uninstall(
                        name,
                        config_dir=self._data_dir / "plugins_config",
                        recycle_dir=self._data_dir / "plugin_recycle",
                        delete_config=delete_config,
                        delete_data=delete_data,
                        plugin_system=self._plugin_system,
                    )
                else:
                    target, result = await self._plugin_system.uninstall_market_plugin(
                        name, delete_config=delete_config, delete_data=delete_data,
                    )
            except Exception as exc:
                await _audit_plugin_action(request, "plugin_uninstall", name, success=False, details={
                    "error": str(exc), "delete_config": delete_config, "delete_data": delete_data,
                })
                raise _plugin_write_error(exc) from exc
            audited = await _audit_plugin_action(request, "plugin_uninstall", name, success=True, details={
                "recycle": str(target), "delete_config": delete_config, "delete_data": delete_data,
                "activation": result["activation"],
            })
            payload = {"status": "ok", "name": name, "recycle": str(target), **result}
            if not audited:
                payload["audit"] = "not_written"
            return payload

        @app.get("/api/plugin-sources")
        async def list_plugin_sources(request: Request):
            await _require_auth(request)
            if not self._plugin_market:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            await self._plugin_market.reload_sources()
            return _market_sources_payload()

        @app.post("/api/plugin-sources")
        async def add_plugin_source(request: Request, body: PluginSourceRequest):
            await _require_auth(request)
            if not self._plugin_market:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            try:
                source = await self._plugin_market.add_source(source_id=body.id, name=body.name, url=body.url)
            except ValueError as exc:
                # 失败也写领域审计, 与 install/update/uninstall 失败路径一致 (#174 审查 P3)。
                await _audit_plugin_action(
                    request, "plugin_source_add", body.id, success=False,
                    details={"error": str(exc)},
                )
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            audited = await _audit_plugin_action(
                request, "plugin_source_add", source.id, success=True, details={"url": source.url},
            )
            payload = {"status": "ok", "source": {"id": source.id, "name": source.name, "url": source.url}}
            if not audited:
                payload["audit"] = "not_written"
            return payload

        @app.delete("/api/plugin-sources/{source_id}")
        async def delete_plugin_source(source_id: str, request: Request):
            await _require_auth(request)
            if not self._plugin_market:
                raise HTTPException(status_code=404, detail="插件市场未启用")
            try:
                await self._plugin_market.remove_source(source_id)
            except ValueError as exc:
                await _audit_plugin_action(
                    request, "plugin_source_remove", source_id, success=False,
                    details={"error": str(exc)},
                )
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            audited = await _audit_plugin_action(
                request, "plugin_source_remove", source_id, success=True, details={},
            )
            payload = {"status": "ok", "id": source_id}
            if not audited:
                payload["audit"] = "not_written"
            return payload

        @app.get("/api/plugins/{name}/config")
        async def get_plugin_config(name: str, request: Request):
            """读取插件配置(schema + 当前值)。"""
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件系统未启用")
            try:
                view = await self._plugin_system.read_plugin_config(name)
            except plugin_business_errors as exc:
                raise _plugin_write_error(exc) from exc
            if view is None:
                raise HTTPException(status_code=404, detail=f"插件 {name} 无配置")
            return view

        @app.post("/api/plugins/{name}/config")
        async def save_plugin_config(name: str, request: Request, body: ConfigUpdateRequest):
            """保存插件配置(schema 校验 + 热生效)。"""
            await _require_auth(request)
            if not self._plugin_system:
                raise HTTPException(status_code=404, detail="插件系统未启用")
            try:
                result = await self._plugin_system.commit_plugin_config(name, body.data)
            except Exception as exc:
                # 已知业务异常统一映射；未知写入故障仍用固定文案，避免私有细节外泄。
                raise _plugin_write_error(exc, unexpected_detail="插件配置保存失败") from exc
            if result is None:
                raise HTTPException(status_code=404, detail=f"插件 {name} 无配置或不存在")
            return {"status": "ok", **result}

        # ── 5. Conversations (对话数据) ──────────────────────

        def _validate_context_route(
            bot_id: str, chat_type: str, chat_id: str, session_id: str | None = None,
        ) -> None:
            try:
                validate_context_route(bot_id, chat_type, chat_id)
                if session_id is not None:
                    validate_session_id(session_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        @app.get("/api/contexts")
        async def list_chats(request: Request):
            await _require_auth(request)
            if not self._context_manager:
                return []
            bots = []
            if self._bot_manager:
                for inst in self._bot_manager.all_bots:
                    chats = await self._context_manager.list_chats(inst.bot_id)
                    bots.append({"bot_id": inst.bot_id, "chats": chats})
            return bots

        @app.get("/api/contexts/{bot_id}/{chat_type}/{chat_id}")
        async def get_chat_sessions(
            bot_id: str, chat_type: str, chat_id: str, request: Request,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id)
            if not self._context_manager:
                return {"sessions": []}
            sessions = await self._context_manager.list_sessions(bot_id, chat_type, chat_id)
            active = await self._context_manager.get_active_session_id(bot_id, chat_type, chat_id)
            return {"sessions": sessions, "active": active}

        @app.get("/api/contexts/{bot_id}/{chat_type}/{chat_id}/session/{session_id}")
        async def get_session_detail(
            bot_id: str, chat_type: str, chat_id: str, session_id: str, request: Request,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id, session_id)
            if not self._context_manager:
                return None
            session = await self._context_manager.get_session(
                bot_id, chat_type, chat_id, session_id
            )
            if session is None or self._persona_service is None:
                return session
            result = dict(session)
            if chat_type == "private":
                try:
                    binding = await self._persona_service.get_session_binding(bot_id, chat_id, session_id)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                result.update({key: binding.get(key) for key in ("effective", "persona_id", "bot_persona_id")})
            else:
                # 群聊只展示 Bot 默认人设，绝不读取私聊绑定。
                cfg = None
                if self._bot_manager is not None:
                    inst = self._bot_manager.get(bot_id)
                    cfg = inst.config if inst else next((
                        item for item in self._bot_manager.list_bot_configs()
                        if item.bot_id == bot_id
                    ), None)
                if cfg is not None:
                    result.update(effective=self._persona_service.resolve_bot(cfg),
                                  persona_id=None, bot_persona_id=getattr(cfg, "persona_id", "persona_001"))
            return result

        @app.post("/api/contexts/{bot_id}/{chat_type}/{chat_id}/session")
        async def create_session(
            bot_id: str, chat_type: str, chat_id: str, request: Request,
            body: SessionCreateRequest,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id)
            if not self._context_manager:
                raise HTTPException(status_code=500, detail="会话管理器不可用")
            sid = await self._context_manager.create_session(
                bot_id, chat_type, chat_id, body.name
            )
            return {"status": "ok", "session_id": sid}

        @app.delete("/api/contexts/{bot_id}/{chat_type}/{chat_id}/session/{session_id}")
        async def delete_session(
            bot_id: str, chat_type: str, chat_id: str, session_id: str, request: Request,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id, session_id)
            if not self._context_manager:
                raise HTTPException(status_code=500, detail="会话管理器不可用")
            try:
                ok = await self._context_manager.delete_session(
                    bot_id, chat_type, chat_id, session_id
                )
            except OSError as exc:
                # 文件被占用等可重试错误: 会话索引与文件已回滚, 明确告诉前端重试。
                raise HTTPException(status_code=409, detail=str(exc))
            if not ok:
                raise HTTPException(status_code=400, detail="无法删除该会话")
            if self._persona_service is not None:
                self._persona_service.invalidate_references()
            return {"status": "ok"}

        @app.post("/api/contexts/{bot_id}/{chat_type}/{chat_id}/session/{session_id}/reset")
        async def reset_session(
            bot_id: str, chat_type: str, chat_id: str, session_id: str, request: Request,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id, session_id)
            if not self._context_manager:
                raise HTTPException(status_code=500, detail="会话管理器不可用")
            ok = await self._context_manager.reset_session(
                bot_id, chat_type, chat_id, session_id
            )
            if not ok:
                raise HTTPException(status_code=404, detail="会话不存在")
            return {"status": "ok"}

        @app.put("/api/contexts/{bot_id}/{chat_type}/{chat_id}/session/{session_id}/message")
        async def update_message(
            bot_id: str, chat_type: str, chat_id: str, session_id: str,
            request: Request, body: MessageUpdateRequest,
        ):
            await _require_auth(request)
            _validate_context_route(bot_id, chat_type, chat_id, session_id)
            if not self._context_manager:
                raise HTTPException(status_code=500, detail="会话管理器不可用")
            ok = await self._context_manager.update_message(
                bot_id, chat_type, chat_id, session_id, body.index, body.content, body.role
            )
            if not ok:
                raise HTTPException(status_code=400, detail="消息索引越界或会话不存在")
            return {"status": "ok"}

        # ── 6. Live Logs (实时日志) ──────────────────────────

        @app.post("/api/logs/ticket")
        async def create_log_ticket(request: Request):
            await _require_auth(request)
            ticket = secrets.token_urlsafe(32)
            self._sse_tickets[ticket] = time.time() + 30
            return {"ticket": ticket}

        @app.get("/api/logs/stream")
        async def log_stream(request: Request):
            # EventSource cannot set Authorization. Exchange the bearer token
            # via POST for a short-lived, one-use ticket so the session token is
            # never placed in URLs, browser history, access logs or Referer.
            ticket = request.query_params.get("ticket", "")
            expiry = self._sse_tickets.pop(ticket, 0) if ticket else 0
            if expiry <= time.time():
                return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

            # Multi-select levels: comma-separated, e.g. ?level=DEBUG,INFO
            raw_levels = request.query_params.get("level", "").upper()
            level_set: set[str] = set()
            if raw_levels:
                for lv in raw_levels.split(","):
                    lv = lv.strip()
                    if lv:
                        level_set.add(lv)

            queue: asyncio.Queue = asyncio.Queue()
            self._active_sse_connections.add(queue)

            async def event_generator() -> AsyncGenerator[dict, None]:
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        try:
                            entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                            if level_set and entry["level"] not in level_set:
                                continue
                            yield {"event": "log", "data": json.dumps(entry, ensure_ascii=False)}
                        except asyncio.TimeoutError:
                            yield {"event": "ping", "data": "keepalive"}
                finally:
                    self._active_sse_connections.discard(queue)

            return EventSourceResponse(event_generator())

        # ── 7. Settings (系统设置) ───────────────────────────

        @app.put("/api/settings/password")
        async def change_password(request: Request, body: PasswordChangeRequest):
            await _require_auth(request)
            if len(body.new_password) < 6:
                raise HTTPException(status_code=400, detail="新密码至少需要 6 个字符")
            try:
                body.new_password.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise HTTPException(status_code=400, detail="新密码包含无效的 Unicode 字符") from exc

            if not self._verify_password(body.old_password, self._password_hash):
                raise HTTPException(status_code=400, detail="原密码错误")

            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            cfg.web_panel.password_hash = self._hash_password(body.new_password)
            cfg.save(self._config_path)
            self._password_hash = cfg.web_panel.password_hash

            # Invalidate all sessions
            self._tokens.clear()

            logger.info("Web panel: admin password changed")
            return {"status": "ok"}

        @app.post("/api/settings/restart")
        async def restart_service(request: Request):
            await _require_auth(request)
            if not self._restart_callback:
                raise HTTPException(status_code=500, detail="重启回调未配置")

            async def _delayed_restart():
                await asyncio.sleep(1.0)
                try:
                    await self._restart_callback()
                except Exception as e:
                    logger.error(f"Restart failed: {e}")

            asyncio.create_task(_delayed_restart())
            return {"status": "ok", "message": "服务即将重启..."}

        # ── 8. Data management (数据管理: 备份/恢复/清理) ──────

        DATA_SCOPES = {"cache", "history", "contexts", "ban", "personas", "database"}

        def _parse_data_scope(scope: Any) -> tuple[list[str] | None, set[str]]:
            """解析范围: 返回 (bots 列表或 None=全部, dirs 集合)。"""
            if not isinstance(scope, dict):
                raise HTTPException(status_code=400, detail="范围参数无效")
            bots_raw = scope.get("bots", "all")
            if bots_raw == "all" or bots_raw is None:
                bot_list: list[str] | None = None
            elif isinstance(bots_raw, list):
                bot_list = [self._safe_id(str(b), "bot_id") for b in bots_raw if str(b)]
            else:
                raise HTTPException(status_code=400, detail="bots 参数无效")
            dirs_raw = scope.get("dirs")
            if not isinstance(dirs_raw, list):
                raise HTTPException(status_code=400, detail="dirs 参数无效")
            dir_set = {str(d) for d in dirs_raw} & DATA_SCOPES
            if not dir_set:
                raise HTTPException(
                    status_code=400,
                    detail="未选择任何数据范围(cache/history/contexts/ban/personas/database)",
                )
            # personas/cache/ban/database 属于全局范围, 不需要 Bot 选择。
            if bot_list == [] and not (dir_set & {"personas", "cache", "ban", "database"}):
                raise HTTPException(status_code=400, detail="未选择任何 Bot")
            return bot_list, dir_set

        def _collect_data_files(
            bot_list: list[str] | None, dir_set: set[str],
        ) -> list[tuple[str, Path]]:
            """收集选定范围内的文件: (zip 内相对路径, 磁盘路径)。"""
            files: list[tuple[str, Path]] = []
            root = self._data_dir

            if "cache" in dir_set:
                cache_dir = root / "cache"
                if cache_dir.exists():
                    for f in cache_dir.rglob("*"):
                        if not f.is_file():
                            continue
                        rel = f.relative_to(cache_dir).as_posix()
                        # song_index 是可重建的派生数据(单份可达数百 MB),
                        # 不纳入备份; 否则 ZIP 体积会被缓存淹没。
                        if rel == "song_index" or rel.startswith("song_index/"):
                            continue
                        files.append((f"cache/{rel}", f))

            if "ban" in dir_set:
                ban_dir = root / "ban"
                if ban_dir.exists():
                    for f in ban_dir.rglob("*"):
                        if f.is_file() and f.name not in {
                            ".transaction-degraded", ".transaction-degraded.tmp",
                        }:
                            files.append((f"ban/{f.relative_to(ban_dir).as_posix()}", f))

            if "personas" in dir_set:
                # 全局共享库，不随 Bot 范围过滤。
                persona_dir = root / "personas"
                if persona_dir.exists():
                    for f in persona_dir.rglob("*"):
                        if f.is_file():
                            files.append((f"personas/{f.relative_to(persona_dir).as_posix()}", f))

            for d in ("history", "contexts"):
                if d not in dir_set:
                    continue
                base = root / d
                if not base.exists():
                    continue
                # history/ 下的子目录既包括 bot 目录(私聊), 也包括群聊合并
                # 目录 group/。按 bot 筛选时只匹配 bot 目录 —— 群合并数据
                # 为所有 bot 共享, 不随单个 bot 的筛选/清理而增删。
                if bot_list is None:
                    bot_dirs = [e for e in base.iterdir() if e.is_dir()]
                else:
                    bot_dirs = [base / b for b in bot_list]
                for bot_dir in bot_dirs:
                    if not bot_dir.exists() or not bot_dir.is_dir():
                        continue
                    for f in bot_dir.rglob("*"):
                        if f.is_file():
                            files.append((
                                f"{d}/{bot_dir.name}/{f.relative_to(bot_dir).as_posix()}",
                                f,
                            ))
            # 删除中的会话文件(tombstone)不属于任何会话, 绝不能进备份包。
            return [(arcname, path) for arcname, path in files
                    if ".deleting-" not in path.name]

        # ── 备份/恢复一致性辅助 (issue #126) ────────────────

        def _database_path() -> Path | None:
            """按全局配置解析主数据库文件路径; 配置不可用时返回 None。"""
            from mohobot.models.config import GlobalConfig
            try:
                cfg = GlobalConfig.load(self._config_path)
                return Path(cfg.database.folder) / cfg.database.file
            except Exception as e:  # noqa: BLE001 - 备份时降级为"无数据库"
                logger.warning(f"读取数据库配置失败: {e}")
                return None

        def _copy_scope_snapshot(
            bot_list: list[str] | None, dir_set: set[str], snapshot_dir: Path,
        ) -> int:
            """在维护协议内把选定范围复制成一份静态快照(之后才允许压缩打包)。"""
            if "contexts" in dir_set:
                iter_context_chats(self._data_dir / "contexts", bot_list)
            copied = 0
            for arcname, path in _collect_data_files(bot_list, dir_set):
                dst = snapshot_dir / arcname
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(path, dst)
                except FileNotFoundError:
                    # history/contexts/personas 是权威数据, 快照期间消失说明状态
                    # 异常; cache/ban 是可重建数据, 允许跳过。
                    if arcname.startswith(("history/", "contexts/", "personas/")):
                        raise ValueError(f"备份源文件在快照期间消失: {arcname}")
                    logger.warning(f"备份跳过已消失的文件: {arcname}")
                    continue
                copied += 1
            # The runtime lazily creates the default session's content on its
            # first completed turn. Materialize that legitimate empty state in
            # the snapshot only; uploaded ZIPs must still contain every member.
            if "contexts" in dir_set:
                for index_path in (snapshot_dir / "contexts").glob("*/private/*/session_index.json"):
                    index = _read_backup_json(index_path, "会话索引")
                    sessions = index.get("sessions", []) if isinstance(index, dict) else []
                    for session in sessions:
                        if not isinstance(session, dict):
                            continue
                        sid = session.get("id")
                        try:
                            validate_session_id(sid)
                        except ValueError as exc:
                            raise ValueError("备份源含非法会话ID") from exc
                        path = index_path.parent / f"{sid}.json"
                        if not path.exists():
                            if sid != "sess_main":
                                raise ValueError(f"备份源会话文件缺失: {sid}.json")
                            path.write_text("[]", encoding="utf-8")
                            copied += 1
            return copied

        def _snapshot_database_to(snapshot_dir: Path) -> int:
            """把在线 SQLite 一致性快照写入快照目录(backup API, WAL 安全)。"""
            from mohobot.db.sqlite_snapshot import snapshot_sqlite
            db_path = _database_path()
            if db_path is None or not db_path.is_file():
                raise ValueError("数据库文件不存在，无法备份数据库")
            snapshot_sqlite(db_path, snapshot_dir / "database" / db_path.name)
            return 1

        async def _snapshot_for_backup(
            bot_list: list[str] | None, dir_set: set[str], snapshot_dir: Path,
        ) -> int:
            """Copy contexts/personas under their locks and history at line cuts.

            History snapshotting shares the append lock and queues later writes;
            the destructive-maintenance barrier must never drop online events.
            """
            from contextlib import AsyncExitStack
            from mohobot.file_store import snapshot_jsonl

            persona = (self._persona_service
                       if "personas" in dir_set and self._persona_service is not None else None)
            context_manager = self._context_manager if "contexts" in dir_set else None
            copied = 0
            async with self._data_maintenance_lock:
                async with AsyncExitStack() as locks:
                    if persona is not None:
                        await locks.enter_async_context(persona.lock)
                    if context_manager is not None:
                        await locks.enter_async_context(context_manager.maintenance_lock)
                    copied = _copy_scope_snapshot(bot_list, dir_set - {"history"}, snapshot_dir)
                    if "history" in dir_set:
                        for arcname, path in _collect_data_files(bot_list, {"history"}):
                            await snapshot_jsonl(path, snapshot_dir / arcname)
                            copied += 1
                if "database" in dir_set:
                    copied += await _data_thread(_snapshot_database_to, snapshot_dir)
                if copied and "contexts" in dir_set:
                    (snapshot_dir / "mohobot-backup.json").write_text(
                        json.dumps({"format": "mohobot-data-backup", "version": 2}),
                        encoding="utf-8")
                    copied += 1
            return copied

        def _read_backup_json(path: Path, what: str) -> Any:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ValueError(f"备份{what}损坏，拒绝恢复: {path.name} ({e})") from e

        def _validate_private_chat_context(chat_dir: Path, *, legacy: bool = False) -> None:
            index_path = chat_dir / "session_index.json"
            if not index_path.is_file():
                raise ValueError(
                    f"备份缺少会话索引，拒绝恢复: {chat_dir.parent.parent.name}/{chat_dir.name}")
            index = _read_backup_json(index_path, "会话索引")
            if not isinstance(index, dict) or not isinstance(index.get("sessions"), list):
                raise ValueError(f"备份会话索引格式非法，拒绝恢复: {chat_dir.name}")
            sessions = index["sessions"]
            if not sessions:
                raise ValueError(f"备份会话索引为空，拒绝恢复: {chat_dir.name}")
            seen: set[str] = set()
            for session in sessions:
                if not isinstance(session, dict):
                    raise ValueError(f"备份会话索引含非法会话，拒绝恢复: {chat_dir.name}")
                sid = session.get("id")
                try:
                    validate_session_id(sid)
                except ValueError as exc:
                    raise ValueError(
                        f"备份会话索引含非法会话ID，拒绝恢复: {chat_dir.name}"
                    ) from exc
                if sid in seen:
                    raise ValueError(f"备份会话索引含重复会话ID，拒绝恢复: {chat_dir.name}")
                seen.add(sid)
                persona_id = session.get("persona_id", "")
                if not isinstance(persona_id, str) or (
                        persona_id and not re.fullmatch(r"persona_[0-9]{3,}", persona_id)):
                    raise ValueError(f"备份会话人设引用格式非法，拒绝恢复: {chat_dir.name}")
                generation = session.get("generation")
                if generation is not None and (
                        not isinstance(generation, str)
                        or not re.fullmatch(r"[0-9a-f]{32}", generation)):
                    raise ValueError(f"备份会话generation格式非法，拒绝恢复: {chat_dir.name}")
            active = index.get("active")
            if not isinstance(active, str) or active not in seen:
                raise ValueError(f"备份会话索引active不存在，拒绝恢复: {chat_dir.name}")
            for session in sessions:
                sid = session["id"]
                file_path = chat_dir / f"{sid}.json"
                if file_path.is_file():
                    data = _read_backup_json(file_path, "会话文件")
                    if not isinstance(data, list):
                        raise ValueError(
                            f"备份会话文件格式非法，拒绝恢复: {chat_dir.name}/{sid}.json")
                else:
                    if legacy and sid == "sess_main":
                        # Old backups legitimately omit the never-written lazy
                        # default. Only materialize this state in the upload copy.
                        file_path.write_text("[]", encoding="utf-8")
                    else:
                        raise ValueError(
                            f"备份会话文件缺失，拒绝恢复: {chat_dir.name}/{sid}.json")
                # 恢复即视为新一代: 在途回复持有的旧 generation 必须失效。
                session["generation"] = secrets.token_hex(16)
            for extra in chat_dir.glob("*.json"):
                if extra.name == "session_index.json" or extra.stem in seen:
                    continue
                if not isinstance(_read_backup_json(extra, "会话文件"), list):
                    raise ValueError(
                        f"备份会话文件格式非法，拒绝恢复: {chat_dir.name}/{extra.name}")
            index_path.write_text(
                json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

        def _validate_group_chat_context(chat_dir: Path) -> None:
            main_path = chat_dir / "main.json"
            # 群聊 main.json 可能从未创建(空会话), 缺失是合法状态, 不补写空文件。
            if main_path.is_file():
                if not isinstance(_read_backup_json(main_path, "群聊会话文件"), list):
                    raise ValueError(f"备份群聊会话文件格式非法，拒绝恢复: {chat_dir.name}")
            for extra in chat_dir.glob("*.json"):
                if extra.name in ("main.json", "session_index.json"):
                    continue
                if not isinstance(_read_backup_json(extra, "群聊会话文件"), list):
                    raise ValueError(
                        f"备份群聊会话文件格式非法，拒绝恢复: {chat_dir.name}/{extra.name}")

        def _validate_restore_contexts(tmp_dir: Path, bot_list: list[str] | None) -> None:
            manifest_path = tmp_dir / "mohobot-backup.json"
            legacy = not manifest_path.exists()
            if not legacy:
                manifest = _read_backup_json(manifest_path, "格式标记")
                if manifest != {"format": "mohobot-data-backup", "version": 2}:
                    raise ValueError("备份格式标记非法或版本不支持")
            context_root = tmp_dir / "contexts"
            if not context_root.exists():
                return
            for chat_type, chat_dir in iter_context_chats(context_root, bot_list):
                if chat_type == "private":
                    _validate_private_chat_context(chat_dir, legacy=legacy)
                else:
                    _validate_group_chat_context(chat_dir)

        def _validate_restore_payload(
            tmp_dir: Path, bot_list: list[str] | None, dir_set: set[str],
        ) -> None:
            """恢复前全量校验: contexts JSON/索引/引用、人设库、SQLite 快照。

            任何校验失败都在替换现有数据之前抛出(→ 400), 现有数据保持原样。
            """
            if "contexts" in dir_set:
                _validate_restore_contexts(tmp_dir, bot_list)
            if "ban" in dir_set:
                from mohobot.ban.store import BanStore

                ban_root = tmp_dir / "ban"
                if not ban_root.is_dir():
                    raise ValueError("备份缺少封禁名单目录，拒绝恢复")
                if ban_root.exists():
                    schemas = {
                        "ban_list.json": ("dict",),
                        "pass_list.json": ("dict",),
                        "banall_list.json": ("list",),
                        "passall_list.json": ("list",),
                    }
                    validated_files = 0
                    reserved_markers = {
                        ".transaction-degraded",
                        ".transaction-degraded.tmp",
                    }
                    for path in sorted(ban_root.rglob("*")):
                        if path.name.casefold() in reserved_markers:
                            raise ValueError(
                                f"备份封禁目录包含事务状态标记，拒绝恢复: "
                                f"{path.relative_to(ban_root).as_posix()}"
                            )
                        if path.name not in schemas:
                            continue  # Preserve forward-compatible auxiliary files.
                        if path.parent != ban_root:
                            raise ValueError(
                                f"备份封禁名单必须位于 ban 根目录，拒绝嵌套路径: "
                                f"{path.relative_to(ban_root).as_posix()}"
                            )
                        if path.is_symlink() or not path.is_file():
                            raise ValueError(
                                f"备份封禁名单路径不是普通文件，拒绝恢复: {path.name}"
                            )
                        parsed = _read_backup_json(path, f"封禁名单 {path.name}")
                        expected = schemas[path.name][0]
                        if (expected == "dict" and not isinstance(parsed, dict)) or (
                            expected == "list" and not isinstance(parsed, list)
                        ):
                            raise ValueError(f"备份封禁名单格式非法，拒绝恢复: {path.name}")
                        try:
                            if expected == "dict":
                                for session, records in parsed.items():
                                    if not isinstance(session, str) or not isinstance(records, list):
                                        raise ValueError("会话记录格式非法")
                                    for record in records:
                                        BanStore._record(record)
                            else:
                                for record in parsed:
                                    BanStore._record(record)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                f"备份封禁名单记录非法，拒绝恢复: {path.name}: {exc}"
                            ) from exc
                        validated_files += 1
                    if validated_files == 0:
                        raise ValueError("备份缺少封禁名单文件，拒绝恢复")
            if "personas" in dir_set:
                source = tmp_dir / "personas" / "personas.json"
                if not source.is_file():
                    raise ValueError("备份缺少人设库文件，拒绝恢复")
                library = _read_backup_json(source, "人设库")
                if not isinstance(library, dict) or not isinstance(library.get("personas"), list):
                    raise ValueError("备份人设库格式非法，拒绝恢复")
            if "database" in dir_set:
                from mohobot.db.sqlite_snapshot import prepare_sqlite_restore
                db_dir = tmp_dir / "database"
                candidates = (sorted(p for p in db_dir.iterdir() if p.is_file())
                              if db_dir.exists() else [])
                if len(candidates) != 1:
                    raise ValueError("备份缺少数据库文件，拒绝恢复")
                prepare_sqlite_restore(candidates[0])

        def _restore_database_paths(tmp_dir: Path) -> tuple[Path, Path]:
            """Resolve the target once, shared by restore and compensation."""
            db_path = _database_path()
            if db_path is None:
                raise ValueError("数据库配置不可用，无法恢复数据库")
            candidates = sorted(p for p in (tmp_dir / "database").iterdir() if p.is_file())
            if len(candidates) != 1:
                raise ValueError("备份缺少数据库文件，拒绝恢复")
            return candidates[0], db_path

        @app.post("/api/data/backup")
        async def backup_data(request: Request, body: ConfigUpdateRequest):
            """按选定范围创建一致性快照后打包下载 zip 备份。"""
            await _require_auth(request)
            bot_list, dir_set = _parse_data_scope(body.data)

            snapshot_dir = Path(tempfile.mkdtemp(prefix="mohobot_backup_snapshot_"))
            tmp_path = tempfile.NamedTemporaryFile(suffix=".zip", delete=False).name
            keep_zip = False
            try:
                file_count = await _snapshot_for_backup(bot_list, dir_set, snapshot_dir)
                if file_count == 0:
                    raise HTTPException(status_code=400, detail="所选范围没有数据")
                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    for path in sorted(snapshot_dir.rglob("*")):
                        if path.is_file():
                            zf.write(path, path.relative_to(snapshot_dir).as_posix())
                keep_zip = True
            except HTTPException:
                raise
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"备份失败: {e}")
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"备份失败: {e}")
            finally:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
                if not keep_zip:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

            from mohobot.utils.time_utils import format_utc8
            fname = f"mohobot_backup_{format_utc8('%Y%m%d_%H%M%S')}.zip"
            logger.info(f"Web panel: 备份完成 ({file_count} 个文件, 范围={sorted(dir_set)})")
            return FileResponse(
                tmp_path,
                media_type="application/zip",
                filename=fname,
                background=BackgroundTask(_remove_file_background(tmp_path)),
            )

        @app.post("/api/data/restore")
        async def restore_data(request: Request):
            """上传 zip 备份并恢复到选定范围(需再次输入密码)。"""
            await _require_auth(request)
            form = await request.form()
            password = str(form.get("password", ""))
            if not self._verify_password(password, self._password_hash):
                raise HTTPException(status_code=400, detail="密码错误")

            try:
                scope = json.loads(str(form.get("scope", "{}")))
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="scope 无效")
            bot_list, dir_set = _parse_data_scope(scope)

            upload = form.get("file")
            if upload is None:
                raise HTTPException(status_code=400, detail="未上传备份文件")
            content = await upload.read()

            tmp_dir = Path(tempfile.mkdtemp(prefix="mohobot_restore_"))
            restored = 0
            try:
                try:
                    with zipfile.ZipFile(io.BytesIO(content)) as zf:
                        # zip slip 防护: 拒绝包含绝对路径/.. 的成员
                        for member in zf.namelist():
                            target = (tmp_dir / member).resolve()
                            try:
                                target.relative_to(tmp_dir.resolve())
                            except ValueError:
                                raise HTTPException(status_code=400, detail="备份文件包含非法路径")
                            if ".." in member.replace("\\", "/").split("/"):
                                raise HTTPException(status_code=400, detail="备份文件包含非法路径")
                        zf.extractall(tmp_dir)
                except zipfile.BadZipFile as e:
                    raise HTTPException(status_code=400, detail=f"备份文件不是有效的 zip: {e}")

                # 恢复前全量校验: contexts JSON/索引/引用、人设库、SQLite 快照。
                # 校验失败直接 400, 现有数据一个字节都不会被替换(issue #126 第 1 点)。
                await _data_thread(_validate_restore_payload, tmp_dir, bot_list, dir_set)

                barrier = self._history_barrier if "history" in dir_set else None
                async with self._data_maintenance_lock:
                    if barrier is not None:
                        await barrier.freeze()
                    try:
                        database = (_restore_database_paths(tmp_dir)
                                    if "database" in dir_set else None)
                        transaction_store = self._ban_store
                        async def restore_transaction():
                            async def apply_restore():
                                async def verify_ban_restore() -> None:
                                    store = self._ban_store
                                    if store is None:
                                        return
                                    if not store._transaction_active:
                                        raise RuntimeError("封禁恢复事务标记未建立")
                                    # A partial ban backup intentionally leaves omitted lists absent.
                                    # Accept those missing paths before the single final refresh, or a
                                    # previously trusted file would be treated as unexpected loss.
                                    store._accept_missing_files()
                                    await store._load_all()
                                    paths = (
                                        store.banlist_path, store.banall_list_path,
                                        store.passlist_path, store.passall_list_path,
                                    )
                                    if not all(
                                        store._file_health.get(path, True) for path in paths
                                    ):
                                        raise RuntimeError("恢复后的封禁名单未通过校验")

                                result = await self._restore_persona_data(
                                    tmp_dir, bot_list, dir_set, database=database,
                                    post_restore=(verify_ban_restore if "ban" in dir_set else None),
                                    finalize_restore=(
                                        (lambda: transaction_store._finish_transaction(paths))
                                        if "ban" in dir_set and transaction_store is not None else None
                                    ),
                                )
                                if "contexts" in dir_set and self._persona_service is not None:
                                    self._persona_service.invalidate_references()
                                return result

                            if "ban" in dir_set and self._ban_store is not None:
                                import copy

                                store = self._ban_store
                                async with store._lock:
                                    cache_snapshot = {
                                        "_ban_cache": copy.deepcopy(store._ban_cache),
                                        "_banall_cache": copy.deepcopy(store._banall_cache),
                                        "_pass_cache": copy.deepcopy(store._pass_cache),
                                        "_passall_cache": copy.deepcopy(store._passall_cache),
                                        "_cache_ts": store._cache_ts,
                                        "_file_health": dict(store._file_health),
                                        "_file_errors": dict(store._file_errors),
                                        "_trusted_files": set(store._trusted_files),
                                        "_file_signatures": dict(store._file_signatures),
                                        "_transaction_degraded": store._transaction_degraded,
                                        "_transaction_active": store._transaction_active,
                                        "_transaction_touched": set(store._transaction_touched),
                                    }
                                    paths = [
                                        store.banlist_path, store.banall_list_path,
                                        store.passlist_path, store.passall_list_path,
                                    ]
                                    if not store._begin_restore_transaction(paths):
                                        raise RuntimeError("无法建立封禁恢复事务标记，未执行恢复")
                                    try:
                                        return await apply_restore()
                                    except BaseException:
                                        # A failed restore must remain fail-closed even when
                                        # directory compensation completed successfully.
                                        for attr, value in cache_snapshot.items():
                                            setattr(store, attr, value)
                                        store._transaction_active = False
                                        store._transaction_degraded = True
                                        raise
                            return await apply_restore()

                        # Only the first request cancellation reaches the
                        # transaction. Keep the lock, barrier and upload alive
                        # through every worker and all compensation awaits.
                        transaction = asyncio.create_task(restore_transaction())
                        restored = await _settle_data_task(transaction, cancel_on_request=True)
                    finally:
                        if barrier is not None:
                            await barrier.thaw()
            except HTTPException:
                raise
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"恢复失败: {e}")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

            logger.info(f"Web panel: 恢复完成 ({restored} 个文件, 范围={sorted(dir_set)})")
            return {"status": "ok", "restored": restored}

        @app.post("/api/data/cleanup")
        async def cleanup_data(request: Request, body: ConfigUpdateRequest):
            """清理选定范围的数据(需再次输入密码)。"""
            await _require_auth(request)
            data = body.data or {}
            password = str(data.get("password", ""))
            if not self._verify_password(password, self._password_hash):
                raise HTTPException(status_code=400, detail="密码错误")
            bot_list, dir_set = _parse_data_scope(data.get("scope", {}))
            if "database" in dir_set:
                raise HTTPException(
                    status_code=400,
                    detail="数据库不能在线批量清理；请使用 SQL 工具或停机维护",
                )
            from contextlib import AsyncExitStack

            # history 被清理时: 先冻结写入并关闭活跃 writer, 避免它们继续写已被
            # unlink 的旧 inode(issue #8 第 1 点)。
            barrier = self._history_barrier if "history" in dir_set else None
            async with self._data_maintenance_lock:
                if barrier is not None:
                    await barrier.freeze()
                try:
                    async with AsyncExitStack() as locks:
                        if "contexts" in dir_set and self._context_manager is not None:
                            if self._persona_service is not None:
                                await locks.enter_async_context(self._persona_service.lock)
                            await locks.enter_async_context(self._context_manager.maintenance_lock)
                        # Snapshot, removal and generation invalidation share the
                        # context barrier: capture_session cannot slip between them.
                        cleaned_context_bots: list[str] = []
                        if "contexts" in dir_set:
                            candidates: set[str] = set()
                            context_root = self._data_dir / "contexts"
                            if context_root.exists():
                                candidates.update(p.name for p in context_root.iterdir() if p.is_dir())
                            known_bots = getattr(self._context_manager, "known_group_bots", None)
                            if callable(known_bots):
                                candidates.update(known_bots())
                            if bot_list is not None:
                                candidates &= set(bot_list)
                            cleaned_context_bots = sorted(candidates)
                        async def cleanup_transaction() -> tuple[int, bool]:
                            if "ban" in dir_set and self._ban_store is not None:
                                async def remove_selected_data() -> int:
                                    return self._cleanup_data(bot_list, dir_set)

                                removed_count, refreshed = await self._ban_store.synchronize_external_update(
                                    remove_selected_data,
                                    allow_missing_files=True,
                                )
                                return removed_count, refreshed
                            return self._cleanup_data(bot_list, dir_set), True

                        try:
                            cleanup_task = asyncio.create_task(
                                cleanup_transaction(), name="panel-data:cleanup"
                            )
                            removed, ban_refreshed = await _settle_data_task(
                                cleanup_task, cancel_on_request=True
                            )
                            if not ban_refreshed:
                                raise HTTPException(
                                    status_code=500,
                                    detail="封禁文件已清理，但运行时名单刷新失败，请检查封禁存储。",
                                )
                        finally:
                            bump_generations = getattr(
                                self._context_manager, "bump_group_generations", None)
                            if callable(bump_generations):
                                for bot_id in cleaned_context_bots:
                                    try:
                                        bump_generations(bot_id)
                                    except Exception as e:
                                        logger.warning(
                                            f"清理后推进群聊 generation 失败({bot_id}): {e}")
                finally:
                    if barrier is not None:
                        await barrier.thaw()
            if "contexts" in dir_set and self._persona_service is not None:
                self._persona_service.invalidate_references()
            logger.info(f"Web panel: 清理完成 (移除 {removed} 个文件, 范围={sorted(dir_set)})")
            return {"status": "ok", "removed": removed}

        # ── 9. 封禁管理 (ban) ──────────────────────────────────

        @app.get("/api/ban")
        async def get_ban_list(request: Request):
            """封禁名单全量(面板可视化)。"""
            await _require_auth(request)
            from mohobot.models.config import GlobalConfig
            cfg = GlobalConfig.load(self._config_path)
            data = await self._ban_store.get_all() if self._ban_store else {}
            return {
                "enabled": cfg.ban.enabled,
                "admins": list(cfg.admins),
                "ban": data.get("ban", {}),
                "ban_all": data.get("ban_all", []),
                "pass": data.get("pass", {}),
                "pass_all": data.get("pass_all", []),
                "file_status": data.get("file_status", {}),
            }

        @app.post("/api/ban/operate")
        async def ban_operate(request: Request, body: ConfigUpdateRequest):
            """面板封禁操作: action=ban|ban-all|pass|pass-all|dec-ban|dec-ban-all|dec-pass|dec-pass-all|reset"""
            await _require_auth(request)
            if self._ban_store is None:
                raise HTTPException(status_code=500, detail="封禁存储不可用")
            data = body.data or {}
            action = str(data.get("action", ""))
            uid = str(data.get("uid", "")).strip()
            raw_session_key = data.get("session_key")
            session_key = raw_session_key.strip() if isinstance(raw_session_key, str) else None
            time_str = str(data.get("time", "") or "0").strip()
            reason = str(data.get("reason", "") or "").strip() or None

            if not uid:
                raise HTTPException(status_code=400, detail="uid 不能为空")
            if action in ("ban", "pass", "dec-ban", "dec-pass") and not session_key:
                raise HTTPException(status_code=400, detail="会话级操作需要 session_key")

            from mohobot.ban.time_utils import timestr_to_int
            try:
                seconds = timestr_to_int(time_str)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"时间格式错误: {time_str!r}")

            if action == "reset":
                if not await self._ban_store.reset_user(uid):
                    raise HTTPException(status_code=400, detail="名单损坏或写入失败，重置未完成")
            elif action.startswith("dec-"):
                target = action[len("dec-"):]
                ok, err = await self._ban_store.delete(
                    target, uid, session_key=session_key, seconds=seconds, reason=reason,
                )
                if not ok:
                    raise HTTPException(status_code=400, detail=err or "未找到记录")
            elif action in ("ban", "ban-all", "pass", "pass-all"):
                ok = await self._ban_store.upsert(
                    action, uid, session_key=session_key,
                    time_val=seconds, reason=reason,
                )
                if not ok:
                    raise HTTPException(status_code=400, detail="操作失败")
            else:
                raise HTTPException(status_code=400, detail=f"未知操作: {action}")

            logger.info(f"Web panel: ban operate {action} uid={uid} session={session_key or '-'}")
            return {"status": "ok"}

        # ── 10. 情感管理 (emotion) ─────────────────────────────

        @app.get("/api/emotion/status")
        async def emotion_status(request: Request):
            """情感系统运行状态快照(队列/burst/熔断/存储统计)。"""
            await _require_auth(request)
            if self._emotion_manager is None:
                raise HTTPException(status_code=500, detail="情感系统未启用(开关修改后需重启)")
            return self._emotion_manager.runtime_status()

        @app.get("/api/emotion/states")
        async def emotion_states(request: Request, bot_id: str):
            """某 bot 的全部用户情感状态(按好感度降序, 跳过零互动用户)。"""
            await _require_auth(request)
            if self._emotion_manager is None:
                raise HTTPException(status_code=500, detail="情感系统未启用(开关修改后需重启)")
            bot_id = self._safe_id(bot_id, "bot_id")
            states = await self._emotion_manager.all_states(bot_id)
            items = [
                state.to_dict()
                for state in states.values()
                if not state.is_initial()
            ]
            items.sort(key=lambda x: (x["favor"], x["intimacy"]), reverse=True)
            return {"states": items}

        @app.post("/api/emotion/operate")
        async def emotion_operate(request: Request, body: ConfigUpdateRequest):
            """面板情感操作: action=set_favor|set_intimacy|set_attitude|reset_user|clear_bot"""
            await _require_auth(request)
            if self._emotion_manager is None:
                raise HTTPException(status_code=500, detail="情感系统未启用(开关修改后需重启)")
            data = body.data or {}
            action = str(data.get("action", ""))
            bot_id = self._safe_id(str(data.get("bot_id", "")), "bot_id")
            user_id = str(data.get("user_id", "")).strip()

            if action == "clear_bot":
                await self._emotion_manager.clear_bot(bot_id)
                logger.info(f"Web panel: emotion clear_bot bot={bot_id}")
                return {"status": "ok"}

            if not user_id:
                raise HTTPException(status_code=400, detail="user_id 不能为空")

            if action in ("set_favor", "set_intimacy"):
                try:
                    value = int(data.get("value"))
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="value 必须是整数")
                state = await (
                    self._emotion_manager.set_favor(bot_id, user_id, value)
                    if action == "set_favor"
                    else self._emotion_manager.set_intimacy(bot_id, user_id, value)
                )
            elif action == "set_attitude":
                text = str(data.get("text", "")).strip()
                if not text:
                    raise HTTPException(status_code=400, detail="text 不能为空")
                state, ok = await self._emotion_manager.set_attitude(bot_id, user_id, text)
                if not ok:
                    raise HTTPException(status_code=400, detail="态度文本不合法(≤20字, 不含特殊符号)")
            elif action == "reset_user":
                state = await self._emotion_manager.reset_user(bot_id, user_id)
            else:
                raise HTTPException(status_code=400, detail=f"未知操作: {action}")

            logger.info(f"Web panel: emotion operate {action} bot={bot_id} user={user_id}")
            return {"status": "ok", "state": state.to_dict()}

        @app.get("/api/emotion/memory")
        async def emotion_memory(request: Request, bot_id: str, user_id: str):
            """某用户的长期记忆记录(只读, 新→旧)。"""
            await _require_auth(request)
            if self._emotion_manager is None:
                raise HTTPException(status_code=500, detail="情感系统未启用(开关修改后需重启)")
            bot_id = self._safe_id(bot_id, "bot_id")
            user_id = user_id.strip()
            if not user_id:
                raise HTTPException(status_code=400, detail="user_id 不能为空")
            records = self._emotion_manager.user_memory(bot_id, user_id)
            stats = self._emotion_manager._memory.user_memory_stats(bot_id, user_id)
            return {"records": records, "stats": stats}

        # ── Static frontend ───────────────────────────────────

        static_dir = Path(__file__).parent / "static"
        static_dir.mkdir(exist_ok=True)

        @app.get("/", response_class=HTMLResponse)
        async def index():
            html_path = static_dir / "index.html"
            if html_path.exists():
                return HTMLResponse(html_path.read_text(encoding="utf-8"))
            return HTMLResponse("<h1>Mohobot Web Panel</h1><p>static/index.html not found</p>")

        @app.get("/api/health")
        async def health(request: Request):
            await _require_auth(request)
            from mohobot.utils.time_utils import now_utc8
            return {"status": "ok", "time": now_utc8().isoformat(),
                    "usage_health": self._get_usage_health()}

    # ── 数据管理辅助 ──────────────────────────────────────────

    async def _restore_persona_data(
        self, tmp_dir: Path, bot_list: list[str] | None, dir_set: set[str], *,
        database: tuple[Path, Path] | None = None, post_restore: Any = None,
        finalize_restore: Any = None,
    ) -> int:
        """Restore and compensate under persona -> context maintenance locks.

        The route owns this task's cancellation lifetime. Every SQLite worker is
        drained before rollback and before either lock or its files can go away.
        """
        import copy
        from contextlib import AsyncExitStack

        from mohobot.db.sqlite_snapshot import restore_sqlite, snapshot_sqlite

        service = self._persona_service
        source = tmp_dir / "personas" / "personas.json"
        restore_library = "personas" in dir_set and source.is_file()
        if "contexts" in dir_set:
            iter_context_chats(tmp_dir / "contexts", bot_list)
        async with AsyncExitStack() as locks:
            if service is None or dir_set == {"database"}:
                if service is None and "personas" in dir_set:
                    raise ValueError("人设服务未配置，无法安全恢复人设库")
                old_library = validated = None
            else:
                await locks.enter_async_context(service.lock)
                library = json.loads((source if restore_library else service.path).read_text(encoding="utf-8"))
                extra_ids = []
                if "contexts" in dir_set:
                    import uuid
                    for index_path in (tmp_dir / "contexts").glob("*/private/*/session_index.json"):
                        bot_id = index_path.parent.parent.parent.name
                        if bot_list is not None and bot_id not in bot_list:
                            continue
                        index = json.loads(index_path.read_text(encoding="utf-8"))
                        sessions = index.get("sessions") if isinstance(index, dict) else None
                        if not isinstance(sessions, list):
                            raise ValueError("备份会话索引格式非法")
                        seen = set()
                        for item in sessions:
                            sid = item.get("id") if isinstance(item, dict) else None
                            try:
                                validate_session_id(sid)
                            except ValueError as exc:
                                raise ValueError("备份包含非法或重复 session ID") from exc
                            if sid in seen:
                                raise ValueError("备份包含非法或重复 session ID")
                            seen.add(sid)
                            pid = item.get("persona_id", "")
                            if not isinstance(pid, str):
                                raise ValueError("备份会话人设引用格式非法")
                            if pid:
                                extra_ids.append(pid)
                            item["generation"] = uuid.uuid4().hex
                            item["persona_id"] = pid
                        if index.get("active") not in seen:
                            raise ValueError("备份活动会话不存在")
                        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
                context_source = tmp_dir / "contexts"
                replaced = {p.name for p in context_source.iterdir()
                            if p.is_dir() and (bot_list is None or p.name in bot_list)} if (
                                "contexts" in dir_set and context_source.exists()) else set()
                validated = await service.validate_restore(
                    library, extra_ids, replaced_context_bots=replaced)
                old_library = copy.deepcopy(service._library)

            # Drain ALL pooled DB writers before taking the context lock. A
            # completed turn holds a shared lease from append through DB commit,
            # so reversing these two locks would deadlock that turn.
            if database is not None:
                from mohobot.db.maintenance import database_gate
                await locks.enter_async_context(database_gate(database[1]).exclusive_async())
            # validate_restore performs its own reference scan under this lock;
            # acquire it afterwards, retaining the persona lock throughout.
            if self._context_manager is not None:
                await locks.enter_async_context(self._context_manager.maintenance_lock)
            targets = []
            for directory in ("cache", "ban"):
                if directory in dir_set and (tmp_dir / directory).is_dir():
                    targets.append(self._data_dir / directory)
            for directory in ("history", "contexts"):
                base = tmp_dir / directory
                if directory in dir_set and base.is_dir():
                    targets.extend(self._data_dir / directory / p.name for p in base.iterdir()
                                   if p.is_dir() and (bot_list is None or p.name in bot_list))
            with tempfile.TemporaryDirectory(prefix=".rollback-", dir=tmp_dir) as rollback:
                saved = []
                for i, target in enumerate(targets):
                    backup = Path(rollback) / str(i)
                    existed = target.exists()
                    if existed:
                        shutil.copytree(target, backup)
                    saved.append((target, backup, existed))

                db_existed = False
                db_snapshot = Path(rollback) / "database.sqlite"
                if database is not None:
                    db_source, db_target = database
                    db_existed = db_target.is_file()
                    if db_target.exists() and not db_existed:
                        raise ValueError("数据库目标不是文件，无法安全恢复")
                    if not db_existed and any(Path(str(db_target) + suffix).exists()
                                              for suffix in ("-wal", "-shm", "-journal")):
                        raise ValueError("数据库缺失但存在日志文件，拒绝覆盖")
                    if db_existed:
                        await _data_thread(snapshot_sqlite, db_target, db_snapshot)

                published = files_started = db_started = False
                try:
                    restored = 0
                    if database is not None:
                        db_started = True
                        await _data_thread(restore_sqlite, db_source, db_target)
                        restored += 1
                    if restore_library:
                        await service._publish(validated)
                        published = True
                    files_started = True
                    restored += self._restore_from(tmp_dir, bot_list, dir_set - {"personas", "database"})
                    if "contexts" in dir_set:
                        bump = getattr(self._context_manager, "bump_group_generations", None)
                        if callable(bump):
                            for target in targets:
                                if target.parent.name == "contexts":
                                    bump(target.name)
                    if post_restore is not None:
                        await post_restore()
                    if finalize_restore is not None and not finalize_restore():
                        raise RuntimeError("封禁恢复完成但事务标记未能安全收尾")
                    return restored + int(restore_library)
                except BaseException as error:
                    failures = []
                    if files_started:
                        for target, backup, existed in saved:
                            try:
                                if target.exists():
                                    shutil.rmtree(target)
                                if existed:
                                    shutil.copytree(backup, target)
                                if target == self._data_dir / "ban" and self._ban_store is not None:
                                    if existed:
                                        self._ban_store._fsync_tree(target)
                                    self._ban_store._fsync_directory(target.parent)
                            except Exception as exc:
                                failures.append(exc)
                    if published:
                        try:
                            await service._publish(old_library)
                        except Exception as exc:
                            failures.append(exc)
                    if db_started:
                        try:
                            if db_existed:
                                await _data_thread(restore_sqlite, db_snapshot, db_target)
                            else:
                                # All SQLite connections owned by our worker have
                                # closed; restore the original absent state too.
                                for suffix in ("-wal", "-shm", "-journal", ""):
                                    Path(str(db_target) + suffix).unlink(missing_ok=True)
                        except Exception as exc:
                            failures.append(exc)
                    if failures:
                        raise RuntimeError(f"恢复补偿失败: {failures}") from error
                    raise

    def _restore_from(
        self, tmp_dir: Path, bot_list: list[str] | None, dir_set: set[str],
    ) -> int:
        """把解压出的备份覆盖到 data 目录(先清空目标再复制)。返回文件数。"""
        if "personas" in dir_set:
            raise ValueError("人设库必须经共享服务校验后恢复")
        restored = 0
        root = self._data_dir

        if "cache" in dir_set:
            src = tmp_dir / "cache"
            dst = root / "cache"
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                # song_index 不在备份内: 恢复 cache 时保留现有索引缓存,
                # 避免一次恢复就把 235MB 派生数据删掉并触发全量重建。
                preserved = None
                if dst.exists():
                    song_index = dst / "song_index"
                    if song_index.exists():
                        preserved = dst.parent / f".song_index_preserve_{os.getpid()}"
                        if preserved.exists():
                            shutil.rmtree(preserved)
                        shutil.move(str(song_index), str(preserved))
                    for child in list(dst.iterdir()):
                        if child.is_dir():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                shutil.copytree(src, dst, dirs_exist_ok=True)
                if preserved is not None and preserved.exists():
                    target = dst / "song_index"
                    if target.exists():
                        shutil.rmtree(target)
                    shutil.move(str(preserved), str(target))
                restored += sum(1 for _ in src.rglob("*") if _.is_file())

        if "ban" in dir_set:
            src = tmp_dir / "ban"
            dst = root / "ban"
            if src.exists():
                if dst.exists():
                    shutil.rmtree(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, dst)
                if self._ban_store is not None:
                    self._ban_store._fsync_tree(dst)
                    self._ban_store._fsync_directory(dst.parent)
                restored += sum(1 for _ in src.rglob("*") if _.is_file())

        for d in ("history", "contexts"):
            if d not in dir_set:
                continue
            src_base = tmp_dir / d
            if not src_base.exists():
                continue
            if bot_list is None:
                src_bots = [e for e in src_base.iterdir() if e.is_dir()]
            else:
                src_bots = [src_base / b for b in bot_list]
            for src_bot in src_bots:
                if not src_bot.exists() or not src_bot.is_dir():
                    continue
                dst_bot = root / d / src_bot.name
                if dst_bot.exists():
                    shutil.rmtree(dst_bot)
                dst_bot.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_bot, dst_bot)
                restored += sum(1 for _ in src_bot.rglob("*") if _.is_file())
        return restored

    def _cleanup_data(
        self, bot_list: list[str] | None, dir_set: set[str],
    ) -> int:
        """删除选定范围的数据。返回移除的文件数。"""
        if "personas" in dir_set:
            raise HTTPException(status_code=400, detail="人设库不能批量清理；请在人设管理页逐个删除，确保没有引用")
        removed = 0
        root = self._data_dir

        if "cache" in dir_set:
            cache_dir = root / "cache"
            if cache_dir.exists():
                for f in cache_dir.rglob("*"):
                    if f.is_file():
                        removed += 1
                shutil.rmtree(cache_dir)
                logger.info("Web panel: cache 已清理")

        if "ban" in dir_set:
            ban_dir = root / "ban"
            if ban_dir.exists():
                removed += sum(1 for _ in ban_dir.rglob("*") if _.is_file())
                shutil.rmtree(ban_dir)
                logger.info("Web panel: ban 已清理")

        for d in ("history", "contexts"):
            if d not in dir_set:
                continue
            base = root / d
            if not base.exists():
                continue
            if bot_list is None:
                bot_dirs = [e for e in base.iterdir() if e.is_dir()]
            else:
                bot_dirs = [base / b for b in bot_list]
            for bot_dir in bot_dirs:
                if not bot_dir.exists() or not bot_dir.is_dir():
                    continue
                removed += sum(1 for _ in bot_dir.rglob("*") if _.is_file())
                shutil.rmtree(bot_dir)
                logger.info(f"Web panel: 已清理 {d}/{bot_dir.name}")
        return removed

    async def _get_system_stats(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "hostname": socket.gethostname(),
            "uptime": time.time() - self._start_time,
        }
        if HAS_PSUTIL:
            # psutil.cpu_percent(interval=...) 同步阻塞, 丢线程池避免卡事件循环
            def _sys():
                mem = psutil.virtual_memory()
                disk = psutil.disk_usage(str(Path.cwd()))
                return {
                    "cpu_percent": psutil.cpu_percent(interval=0.3),
                    "cpu_count": psutil.cpu_count(),
                    "memory": {
                        "total": mem.total,
                        "used": mem.used,
                        "percent": mem.percent,
                    },
                    "disk": {
                        "total": disk.total,
                        "used": disk.used,
                        "percent": disk.percent,
                    },
                }
            import asyncio
            result.update(await asyncio.to_thread(_sys))
        else:
            result["cpu_percent"] = None
            result["memory"] = None
            result["disk"] = None
        return result

    async def _get_framework_stats(self) -> dict[str, Any]:
        """Framework-level stats: message counts from history files.

        history 目录可能很大(数百 MB/数百文件), 全量逐行计数会阻塞事件循环
        且耗时十几秒 —— 丢线程池执行, 并做文件级增量: 只重新计数 size/mtime
        变化的文件, 结果 5s 节流, 并发请求在同一把锁内合并。
        """
        now = time.time()
        if self._fw_stats_cache is not None and now - self._fw_stats_cache[0] < 5:
            return self._fw_result(self._fw_stats_cache[1], now)
        async with self._fw_stats_lock:
            now = time.time()
            if self._fw_stats_cache is not None and now - self._fw_stats_cache[0] < 5:
                return self._fw_result(self._fw_stats_cache[1], now)
            if not self._fw_baseline_loaded:
                self._fw_baseline_loaded = True
                self._fw_load_baseline()
            counts, changed = await asyncio.to_thread(self._fw_scan_incremental)
            if changed:
                asyncio.create_task(asyncio.to_thread(self._fw_save_baseline))
            self._fw_stats_cache = (now, counts)
            return self._fw_result(counts, now)

    def _fw_result(self, counts: dict[str, int], now: float) -> dict[str, Any]:
        return {
            "start_time": self._start_time,
            "uptime": now - self._start_time,
            "total_messages": counts["total_messages"],
            "history_files": counts["history_files"],
            "context_files": counts["context_files"],
            "bot_count": self._bot_manager.bot_count if self._bot_manager else 0,
        }

    def _fw_load_baseline(self) -> None:
        """从落盘基线恢复上次统计(启动后首次请求免 14s 全量扫描)。"""
        path = self._data_dir / "stats" / "history_counts.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or not isinstance(data.get("files"), dict):
                return
            for rel, item in data["files"].items():
                size, mtime_ns, lines = item
                if type(size) is int and type(mtime_ns) is int and type(lines) is int and size >= 0:
                    self._fw_file_state[rel] = {"size": size, "mtime_ns": mtime_ns, "lines": lines}
        except (OSError, ValueError, TypeError):
            pass  # 无基线或基线损坏: 走一次全量扫描重建

    def _fw_save_baseline(self) -> None:
        """原子落盘基线: 文件账本 + 聚合计数。失败仅影响下次重启后首次扫描。"""
        path = self._data_dir / "stats" / "history_counts.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"version": 1, "files": {
                rel: [s["size"], s["mtime_ns"], s["lines"]]
                for rel, s in self._fw_file_state.items()
            }}, ensure_ascii=False)
            fd, temporary = tempfile.mkstemp(prefix=".fwcounts-", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError as exc:
            logger.debug(f"Failed to save history counts baseline: {exc}")

    def _fw_scan_incremental(self) -> tuple[dict[str, int], bool]:
        """增量扫描 history 目录: 只重数变化的 .jsonl, 删除的文件移出账本。

        返回 (聚合计数, 是否有变化需要落盘)。
        """
        data_dir = self._data_dir
        history_dir = data_dir / "history"
        states = self._fw_file_state
        seen: set[str] = set()
        changed = False

        def _count(f: Path) -> int:
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    return sum(1 for line in fh if line.strip())
            except OSError:
                return 0

        if history_dir.exists():
            for entry in history_dir.iterdir():
                if not entry.is_dir():
                    continue
                # 群聊合并目录 history/group/*.jsonl(单层) + bot 目录
                # {bot_id}/private/*.jsonl(两层)
                if entry.name == "group":
                    sub_dirs = [entry]
                else:
                    sub_dirs = [d for d in entry.iterdir() if d.is_dir()]
                for d in sub_dirs:
                    for f in d.iterdir():
                        if f.suffix != ".jsonl":
                            continue
                        rel = str(f.relative_to(data_dir)).replace("\\", "/")
                        seen.add(rel)
                        try:
                            st = f.stat()
                        except OSError:
                            continue
                        prev = states.get(rel)
                        if prev and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns:
                            continue
                        lines: int | None = None
                        if prev and st.st_size > prev["size"]:
                            # 追加写入(写入方逐行追加): 只数新增字节段的行,
                            # 避免活跃大群文件(几十 MB)被整文件重数。
                            # 末尾不足一整行的残留留到下次(size 记为已数到的位置)。
                            try:
                                with open(f, "rb") as fh:
                                    fh.seek(prev["size"])
                                    added = fh.read().decode("utf-8", errors="replace")
                                if added and not added.endswith("\n"):
                                    added = added[:added.rfind("\n") + 1]
                                lines = prev["lines"] + sum(
                                    1 for line in added.splitlines() if line.strip())
                                counted_size = prev["size"] + len(added.encode("utf-8"))
                            except OSError:
                                lines = None
                        if lines is None:
                            counted_size = st.st_size
                            lines = _count(f)
                        states[rel] = {"size": counted_size, "mtime_ns": st.st_mtime_ns,
                                       "lines": lines}
                        changed = True
        removed = [rel for rel in states if rel not in seen]
        for rel in removed:
            del states[rel]
            changed = True

        counts: dict[str, int] = {
            "total_messages": sum(s["lines"] for s in states.values()),
            "history_files": len(states),
        }
        # 会话文件数量目录小(~两千个), 全量 stat 约 0.1s, 保持每次现算
        context_files = 0
        contexts_dir = data_dir / "contexts"
        if contexts_dir.exists():
            for bot_dir in contexts_dir.iterdir():
                if bot_dir.is_dir():
                    for chat_type in bot_dir.iterdir():
                        if chat_type.is_dir():
                            for user_dir in chat_type.iterdir():
                                if user_dir.is_dir():
                                    context_files += sum(
                                        1 for f in user_dir.iterdir() if f.suffix == ".json")
        counts["context_files"] = context_files
        return counts, changed

    def _get_unbound_list(self) -> list[dict[str, Any]]:
        """未绑定 bot 的在线连接(接受但不处理消息)。"""
        if not self._bot_manager:
            return []
        return [
            {
                "qq": inst.qq,
                "nickname": inst.nickname,
                "online": True,
                "bound": False,
            }
            for inst in self._bot_manager.unbound_connections
        ]

    async def _get_bot_list(self) -> list[dict[str, Any]]:
        """List bots with online status and message counts."""
        bots = []
        if not self._bot_manager:
            return bots
        for inst in self._bot_manager.all_bots:
            bots.append({
                "bot_id": inst.bot_id,
                "qq": inst.qq,
                "nickname": inst.nickname,
                "online": True,
                "connected_at": inst.connected_at,
                "connected_for": time.time() - inst.connected_at,
                "message_count": inst.message_count,
                "enabled": inst.config.enabled,
            })
        return bots

    async def _get_llm_usage(self) -> dict[str, Any]:
        """LLM token usage stats from the llm service."""
        if self._llm_service:
            try:
                return await self._llm_service.get_usage_stats()
            except Exception as e:
                logger.error(f"Failed to get LLM usage: {e}")
        return {"totals": {"calls": 0, "total_tokens": 0},
                "per_model": {}, "today": {"calls": 0, "total_tokens": 0}}

    # ── Server lifecycle ──────────────────────────────────────

    async def start(self) -> None:
        """Start the uvicorn server."""
        import uvicorn
        logger.info("Starting web panel...")
        config = uvicorn.Config(
            self._app,
            host=self._host,
            port=self._port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        self._server_instance = server
        # 记录承载 serve() 的任务, 供 stop() 优雅等待排空在途请求
        self._serve_task = asyncio.current_task()
        await server.serve()

    async def stop(self) -> None:
        """Stop the uvicorn server + remove the loguru sink (防重启堆积).

        两阶段关闭:
        1. 优雅阶段: should_exit=True 后等待 serve 任务自行退出——uvicorn
           会先排空(drain)在途请求再关监听, 避免硬杀浏览器在途请求
           (面板重启时曾导致 audit 中间件抛 "No response returned" 噪音);
        2. 兜底阶段: serve 任务已结束但 sockets 仍在(启动竞态: serve()
           "绑定后直接 return" 跳过 shutdown → 端口泄漏), 或优雅等待
           超时(卡死), 才强制关闭 server sockets 保证端口可重绑。
        """
        server = getattr(self, "_server_instance", None)
        if server is not None:
            server.should_exit = True
            serve_task = getattr(self, "_serve_task", None)
            drained = False
            if serve_task is not None and not serve_task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(serve_task), timeout=8.0,
                    )
                    drained = True
                except asyncio.TimeoutError:
                    logger.warning(
                        "Web panel graceful shutdown timed out, forcing socket close"
                    )
                except (asyncio.CancelledError, Exception):
                    pass
            if not drained:
                for s in list(getattr(server, "servers", None) or []):
                    try:
                        s.close()
                    except Exception:
                        pass
            logger.info("Web panel stopped")
        # 移除本面板安装的 loguru sink,避免重启后重复收到日志
        sink_id = getattr(self, "_sink_id", None)
        if sink_id is not None:
            from loguru import logger as lg
            try:
                lg.remove(sink_id)
            except Exception:
                pass
            self._sink_id = None
