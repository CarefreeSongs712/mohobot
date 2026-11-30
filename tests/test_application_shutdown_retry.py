"""Shutdown failure must finish core cleanup and preserve retryable state."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as application_main
from mohobot.models.config import GlobalConfig
from mohobot.services.task_supervisor import TaskSupervisor


def test_emotion_disk_failure_closes_wired_application_and_retries(tmp_path: Path):
    async def run():
        cfg = GlobalConfig()
        cfg.data_dir = str(tmp_path / "data")
        cfg.plugins_dir = str(tmp_path / "plugins")
        cfg.database.folder = str(tmp_path / "database")
        cfg.interceptor.keyword_file = str(tmp_path / "keywords.json")
        cfg.music_knowledge = {"enabled": False}
        cfg.context_summary_sweep_enabled = False
        cfg.emotion.enabled = True
        cfg.web_panel.enabled = True
        cfg.web_panel.password_hash = application_main.WebPanel._hash_password("offline-test-only")
        config = tmp_path / "config.yaml"
        cfg.save(config)
        app = application_main.MohobotApplication(str(config))
        engines = []
        with patch.object(app, "_run_web_panel", new=AsyncMock()), patch.object(app, "_maybe_start_review_panel"), patch.object(application_main.LLMService, "_provider_identities", return_value={"chat": None, "vision": None, "emotion": None}), patch.object(application_main.WSServer, "start", new=AsyncMock()), patch.object(application_main.WSServer, "stop", new=AsyncMock()) as ws_stop:
            try:
                await app.startup()
                engines.append(app._database_manager._engine)
                emotion, supervisor = app._emotion_manager, app._task_supervisor
                await emotion.set_favor("bot", "user", 7)
                panel, handler, usage = app._web_panel, app._message_handler, app._usage_recorder
                with patch.object(panel, "stop", new=AsyncMock(wraps=panel.stop)) as panel_stop, patch.object(handler, "close", new=AsyncMock(wraps=handler.close)) as history_close, patch.object(usage, "close", new=AsyncMock(wraps=usage.close)) as usage_close, patch.object(emotion._store, "save", new=AsyncMock(side_effect=OSError("synthetic full disk"))):
                    try:
                        await app.restart()
                    except RuntimeError as exc:
                        assert "saved" in str(exc)
                    else:
                        raise AssertionError("failed persistence must block reassembly")
                    panel_stop.assert_awaited_once()
                    ws_stop.assert_awaited_once()
                    history_close.assert_awaited_once()
                    usage_close.assert_awaited_once()
                    assert supervisor.stopping, "failure left supervisor accepting tasks"
                    assert app._emotion_manager is emotion
                    assert emotion._store.stats()["dirty_bots"] == 1
                    with patch.object(application_main.GlobalConfig, "load", side_effect=AssertionError("new assembly bypassed failed shutdown")):
                        try:
                            await app.startup()
                        except RuntimeError as exc:
                            assert "shutdown" in str(exc)
                        else:
                            raise AssertionError("startup discarded unpersisted emotion state")
                await app.restart()
                engines.append(app._database_manager._engine)
                assert app._emotion_manager is not emotion
                assert emotion._store.stats()["dirty_bots"] == 0
                restored = await app._emotion_manager.get_state("bot", "user")
                assert restored.favor == 7
            finally:
                await app.shutdown()
                if app._database_manager is not None:
                    engines.append(app._database_manager._engine)
                for engine in engines:
                    engine.dispose()
    asyncio.run(run())


def test_pending_supervisor_task_blocks_restart_until_same_task_finishes():
    async def run():
        app = application_main.MohobotApplication()
        supervisor = TaskSupervisor()
        app._task_supervisor = supervisor
        app._ws_server = SimpleNamespace(stop=AsyncMock())
        app._message_handler = SimpleNamespace(close=AsyncMock())
        app.startup = AsyncMock()
        entered, release = asyncio.Event(), asyncio.Event()

        async def pending_work():
            entered.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        task = supervisor.create_task(pending_work(), name="late-cleanup", owner="events")
        shutdown = supervisor.shutdown

        async def short_shutdown():
            return await shutdown(timeout=0.01)

        supervisor.shutdown = AsyncMock(side_effect=short_shutdown)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
                try:
                    await app.restart()
                except TimeoutError as exc:
                    assert "supervisor" in str(exc)
                else:
                    raise AssertionError("pending task must block new application assembly")
                assert app._shutdown_retry_required
                assert task in supervisor._tasks and not task.done()
                app.startup.assert_not_awaited()
                app._ws_server.stop.assert_awaited_once()
                app._message_handler.close.assert_awaited_once()
                release.set()
                await task
                await app.restart()
                assert supervisor.shutdown.await_count == 2
                assert not app._shutdown_retry_required
                app.startup.assert_awaited_once()
                app._ws_server.stop.assert_awaited_once()
                app._message_handler.close.assert_awaited_once()
        finally:
            release.set()
            await task
    asyncio.run(run())


def test_shutdown_stages_retry_only_failed_resources_after_emotion_error():
    async def run():
        app = application_main.MohobotApplication()
        app._plugin_system = SimpleNamespace(close_admission=Mock(), shutdown_plugins=AsyncMock())
        app._emotion_manager = SimpleNamespace(shutdown=AsyncMock(side_effect=OSError("emotion disk error")))
        app._tts_service = SimpleNamespace(stop=AsyncMock(side_effect=ValueError("tts cleanup error")))
        app._ws_server = SimpleNamespace(stop=AsyncMock())
        app._llm_service = SimpleNamespace(close=AsyncMock())
        app._image_cache = SimpleNamespace(close=AsyncMock())
        app._message_handler = SimpleNamespace(close=AsyncMock())
        app._usage_recorder = SimpleNamespace(close=AsyncMock())
        app._task_supervisor = SimpleNamespace(cancel_owner=AsyncMock(), shutdown=AsyncMock())
        app.startup = AsyncMock()
        with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
            try:
                await app.restart()
            except OSError as exc:
                assert str(exc) == "emotion disk error"
            else:
                raise AssertionError("failed phase must not look successful")
            app.startup.assert_not_awaited()
            app._ws_server.stop.assert_awaited_once()
            app._llm_service.close.assert_awaited_once()
            app._message_handler.close.assert_awaited_once()
            app._usage_recorder.close.assert_awaited_once()
            app._task_supervisor.shutdown.assert_awaited_once()
            app._emotion_manager.shutdown.side_effect = None
            app._tts_service.stop.side_effect = None
            await app.restart()
            assert app._emotion_manager.shutdown.await_count == 2
            assert app._tts_service.stop.await_count == 2
            app._message_handler.close.assert_awaited_once()
            app._usage_recorder.close.assert_awaited_once()
            app._plugin_system.shutdown_plugins.assert_awaited_once()
            app.startup.assert_awaited_once()
    asyncio.run(run())
