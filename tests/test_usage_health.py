"""Usage failure/recovery health, auth, caching and chat isolation regression."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from loguru import logger

from mohobot.services.usage import UsageRecorder
from mohobot.web_panel.app import WebPanel


def _usage():
    return SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=8))


async def test_usage_failure_counts_throttling_recovery_and_safe_diagnostics(tmp_path):
    recorder = UsageRecorder(str(tmp_path))
    now, logs = [1000.0], []
    clock = SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0])
    sink = logger.add(lambda entry: logs.append((entry.record["level"].name, str(entry))))
    try:
        assert recorder.health_snapshot()["status"] == "idle"
        with patch("mohobot.services.usage.time", clock):
            with patch.object(recorder._writer, "append", new=AsyncMock(
                side_effect=OSError("secret-payload /private/data user-text"))):
                for _ in range(4):
                    await recorder.record(_usage(), model="mock")
                h = recorder.health_snapshot()
                assert (h["success_count"], h["failure_count"], h["consecutive_failures"]) == (0, 4, 4)
                assert h["status"] == "degraded" and h["last_failure_at"] == 1000
                assert h["last_error_type"] == "OSError"
                assert len([m for level, m in logs if level == "WARNING"]) == 1
                now[0] += 29
                await recorder.record(_usage(), model="mock")
                now[0] += 1
                await recorder.record(_usage(), model="mock")
                assert len([m for level, m in logs if level == "WARNING"]) == 2
            await recorder.record(_usage(), model="mock")
            await recorder.record(None, model="tts", module="tts", chars=12)
            h = recorder.health_snapshot()
            assert h["status"] == "ok" and h["success_count"] == 2
            assert h["failure_count"] == 6 and h["consecutive_failures"] == 0
            assert h["last_success_at"] == 1030 and h["last_failure_at"] == 1030
            assert len([m for level, m in logs if level == "INFO"]) == 1
            # A new outage after recovery warns immediately, even within 30s.
            with patch.object(recorder._writer, "append", new=AsyncMock(side_effect=OSError("again"))):
                await recorder.record(_usage(), model="mock")
            assert len([m for level, m in logs if level == "WARNING"]) == 3
        rendered = json.dumps(recorder.health_snapshot()) + str(logs)
        assert "secret-payload" not in rendered and "/private/data" not in rendered
        h["failure_count"] = -1
        assert recorder.health_snapshot()["failure_count"] == 7
    finally:
        logger.remove(sink)
        await recorder.close()


async def test_usage_skip_cancel_and_concurrent_token_character_records(tmp_path):
    recorder = UsageRecorder(str(tmp_path))
    try:
        for chars in (0, -1):
            await recorder.record(None, model="mock", chars=chars)
        assert recorder.health_snapshot()["status"] == "idle"
        with patch.object(recorder._writer, "append", new=AsyncMock(side_effect=asyncio.CancelledError)):
            try:
                await recorder.record(_usage(), model="mock")
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("usage recording swallowed caller cancellation")
        assert recorder.health_snapshot()["failure_count"] == 0
        await asyncio.gather(*(
            recorder.record(_usage() if i % 2 else None, model="mock", chars=0 if i % 2 else 9)
            for i in range(30)
        ))
        assert recorder.health_snapshot()["success_count"] == 30
    finally:
        await recorder.close()
    rows = [json.loads(line) for line in (tmp_path / "stats/llm_usage.jsonl").read_text().splitlines()]
    assert len(rows) == 30 and len({r["request_id"] for r in rows}) == 30
    assert sum(r["chars"] for r in rows) == 15 * 9
    assert sum(r["total_tokens"] for r in rows) == 15 * 18
    assert sum(r["cached_tokens"] for r in rows) == 15 * 8


async def test_usage_health_api_auth_and_fresh_status_beside_cached_aggregates(tmp_path):
    recorder = UsageRecorder(str(tmp_path))
    cached = {"totals": {"total_tokens": 18}, "sessions": [], "users": [], "bots": []}
    llm = SimpleNamespace(**{name: AsyncMock(return_value=cached) for name in (
        "get_session_usage_stats", "get_user_usage_stats", "get_module_usage_stats")})
    panel = WebPanel(data_dir=str(tmp_path), config_path=str(tmp_path / "config.yaml"),
                     password_hash=WebPanel._hash_password("test-only"),
                     llm_service=llm, usage_recorder=recorder)
    panel._tokens["test-only-token"] = time.time() + 60
    headers = {"Authorization": "Bearer test-only-token"}
    panel._get_system_stats = AsyncMock(return_value={})
    panel._get_framework_stats = AsyncMock(return_value={})
    panel._get_bot_list = AsyncMock(return_value=[])
    panel._get_llm_usage = AsyncMock(return_value=cached)
    paths = ("/api/health", "/api/dashboard", "/api/usage/sessions",
             "/api/usage/users", "/api/usage/modules")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel._app),
                                    base_url="http://panel.test") as client:
            for path in paths:
                assert (await client.get(path)).status_code == 401
                first = await client.get(path, headers=headers)
                assert first.status_code == 200
                assert first.json()["usage_health"]["status"] == "idle"
            with patch.object(recorder._writer, "append", new=AsyncMock(side_effect=OSError("private"))):
                await recorder.record(_usage(), model="mock")
            for path in paths:
                body = (await client.get(path, headers=headers)).json()
                assert body["usage_health"]["status"] == "degraded"
                assert body["usage_health"]["failure_count"] == 1
                assert "private" not in json.dumps(body)
                if path == "/api/health":
                    assert body["status"] == "ok" and body["time"]
            assert "usage_health" not in cached, "health must not mutate cached aggregation results"
            await recorder.record(_usage(), model="mock")
            assert (await client.get(paths[0], headers=headers)).json()["usage_health"]["status"] == "ok"
            panel._usage_recorder = None
            for path in paths:
                assert (await client.get(path, headers=headers)).json()["usage_health"]["status"] == "not_configured"
    finally:
        await recorder.close()
        await panel._audit.close()
        logger.remove(panel._sink_id)


async def test_failed_usage_recording_keeps_reply_context_db_and_emotion(tmp_path):
    from mohobot.bot_manager import BotInstance, BotManager
    from mohobot.context_manager import ContextManager
    from mohobot.llm_service import LLMService
    from mohobot.message_handler import MessageHandler
    from mohobot.models.config import GlobalConfig, ReplyConfig
    from mohobot.models.onebot import PrivateMessageEvent

    class Completions:
        async def create(self, **kw):
            if kw.get("stream"):
                async def chunks():
                    yield SimpleNamespace(usage=_usage(), choices=[SimpleNamespace(
                        delta=SimpleNamespace(content="正常回复", tool_calls=None))])
                return chunks()
            return SimpleNamespace(usage=_usage(), choices=[SimpleNamespace(
                message=SimpleNamespace(content="正常回复", tool_calls=None))])

    for stream, segment in ((True, True), (True, False), (False, True)):
        root = tmp_path / f"{stream}-{segment}"
        recorder = UsageRecorder(str(root))
        bm = BotManager(data_dir=str(root))
        cfg = bm.create_bot(qq=111, nickname="测试")
        bm._bots[cfg.bot_id] = BotInstance(cfg.bot_id, None, cfg)
        ctx = ContextManager(data_dir=str(root), summary_enabled=False)
        with patch.object(LLMService, "_provider_identities", return_value={
            "chat": None, "vision": None, "emotion": None,
        }):
            llm = LLMService(GlobalConfig(data_dir=str(root)), usage_recorder=recorder)
        llm._available = True
        llm._chat_client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        llm._build_messages = AsyncMock(return_value=[{"role": "user", "content": "你好"}])
        sent, rows, turns = [], [], []

        async def send(bot_id, chat_id, message, **kw):
            sent.append(message)

        ws = SimpleNamespace(_bot_manager=bm, send_private_msg=send)
        db = SimpleNamespace(add_conversation=lambda *a, **k: rows.append(a))
        emotion = SimpleNamespace(
            enabled=True, build_context_block=AsyncMock(return_value=""),
            schedule_turn=lambda *a: turns.append(a),
        )
        h = MessageHandler(ws, ctx, llm, None, data_dir=str(root), database_manager=db,
                           emotion_manager=emotion, reply_config=ReplyConfig(
                               stream=stream, segment_reply=segment,
                               segment_delay_min=0, segment_delay_max=0))
        ev = PrivateMessageEvent.from_dict({
            "time": 1, "self_id": 111, "post_type": "message", "message_id": 1,
            "user_id": 999, "message": "你好", "sender": {"user_id": 999},
        })
        try:
            with patch.object(recorder._writer, "append", new=AsyncMock(side_effect=OSError("disk"))):
                await h.handle_event(cfg.bot_id, ev, {"message": "你好"})
            assert "正常回复" in str(sent)
            saved = await ctx.load_context(cfg.bot_id, "private", "999")
            assert len(saved) == 2 and saved[-1]["content"] == "正常回复"
            assert len(rows) == 2 and len(turns) == 1
            assert recorder.health_snapshot()["status"] == "degraded"
        finally:
            await h.close()
            await recorder.close()
