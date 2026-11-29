"""Unified asynchronous token usage recording and process-local write health."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from loguru import logger

from mohobot.file_store import JSONLWriter


class UsageRecorder:
    """Writes compatible JSONL records without failing an otherwise valid chat."""

    _WARNING_INTERVAL = 30.0

    def __init__(self, data_dir: str = "./data") -> None:
        self._writer = JSONLWriter(Path(data_dir) / "stats" / "llm_usage.jsonl")
        self._success_count = 0
        self._failure_count = 0
        self._consecutive_failures = 0
        self._last_success_at: float | None = None
        self._last_failure_at: float | None = None
        self._last_error_type: str | None = None
        self._last_warning_at: float | None = None

    def health_snapshot(self) -> dict[str, Any]:
        """A detached snapshot; counts cover this recorder's current process only.

        Idle means no completed record attempt, not proven storage health. Only
        exception types are exposed; exception messages may contain private paths
        or payloads. State updates after append have no await and are atomic with
        respect to other tasks on the application's single event loop.
        """
        status = "degraded" if self._consecutive_failures else (
            "ok" if self._success_count else "idle"
        )
        return {
            "status": status,
            "scope": "process",
            "success_count": self._success_count,
            "failure_count": self._failure_count,
            "consecutive_failures": self._consecutive_failures,
            "last_success_at": self._last_success_at,
            "last_failure_at": self._last_failure_at,
            "last_error_type": self._last_error_type,
        }

    async def record(
        self,
        usage: Any,
        *,
        model: str,
        bot_id: str = "",
        module: str = "chat",
        kind: str = "chat",
        request_id: str | None = None,
        provider: str = "openai-compatible",
        chat_type: str = "",
        chat_id: str = "",
        user_id: str = "",
        chars: int = 0,
    ) -> None:
        if usage is None and chars <= 0:
            return
        try:
            # OpenAI prompt_tokens_details.cached_tokens, then DeepSeek fallback.
            details = getattr(usage, "prompt_tokens_details", None)
            cached = int(getattr(details, "cached_tokens", 0) or 0)
            if not cached:
                cached = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
            prompt_total = int(getattr(usage, "prompt_tokens", 0) or 0)
            if prompt_total or cached:
                pct = (cached * 100 // prompt_total) if prompt_total else 0
                logger.debug(
                    f"[llm-cache] bot={bot_id} module={module} kind={kind} "
                    f"prompt={prompt_total} cached={cached} hit={pct}%"
                )
            record = {
                "time": time.time(),
                "request_id": request_id or uuid.uuid4().hex,
                "bot_id": bot_id,
                "module": module,
                "kind": kind,
                "provider": provider,
                "model": model,
                "chat_type": chat_type,
                "chat_id": chat_id,
                "user_id": user_id,
                "prompt_tokens": prompt_total,
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
                "cached_tokens": cached,
                "chars": int(chars),
            }
            await self._writer.append(record)
        except Exception as exc:
            # CancelledError is a BaseException and deliberately propagates.
            self._failure_count += 1
            self._consecutive_failures += 1
            self._last_failure_at = time.time()
            self._last_error_type = type(exc).__name__
            now = time.monotonic()
            if (self._consecutive_failures == 1 or self._last_warning_at is None
                    or now - self._last_warning_at >= self._WARNING_INTERVAL):
                self._last_warning_at = now
                logger.warning(
                    "[usage] recording degraded: error_type={} failures={} consecutive={}; "
                    "usage statistics may be incomplete",
                    self._last_error_type, self._failure_count, self._consecutive_failures,
                )
            return
        self._success_count += 1
        self._last_success_at = time.time()
        if self._consecutive_failures:
            logger.info("[usage] recording recovered after {} consecutive failures; "
                        "process failures={}", self._consecutive_failures, self._failure_count)
        self._consecutive_failures = 0

    async def close(self) -> None:
        await self._writer.close()
