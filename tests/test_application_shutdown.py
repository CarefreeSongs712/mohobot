"""Application cleanup must survive plugin retirement failure without replacing it."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import MohobotApplication
from mohobot.interceptors.plugin_system import PluginSystem


def _application(plugin_system):
    app = MohobotApplication()
    app._plugin_system = plugin_system
    app._emotion_manager = None
    app._ws_server = SimpleNamespace(stop=AsyncMock())
    app._llm_service = SimpleNamespace(close=AsyncMock())
    app._image_cache = SimpleNamespace(close=AsyncMock())
    app._message_handler = SimpleNamespace(close=AsyncMock())
    app._usage_recorder = SimpleNamespace(close=AsyncMock())
    app._task_supervisor = SimpleNamespace(cancel_owner=AsyncMock(), shutdown=AsyncMock())
    app.startup = AsyncMock()
    return app


def test_plugin_shutdown_failure_flushes_core_and_retries_before_restart(tmp_path: Path) -> None:
    async def run() -> None:
        directory = tmp_path / "plugins" / "application_shutdown_probe"
        directory.mkdir(parents=True)
        (directory / "main.py").write_text(
            "class Plugin:\n"
            "    fail = True\n"
            "    async def on_shutdown(self):\n"
            "        if self.fail: raise RuntimeError('synthetic shutdown failure')\n",
            encoding="utf-8",
        )
        system = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
        assert await system.load_plugins() == 1
        old = system._plugins[0]
        instance, imports = old["instance"], old["_imports"]
        app = _application(system)
        try:
            with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
                try:
                    await app.restart()
                except RuntimeError as exc:
                    assert "application_shutdown_probe" in str(exc)
                else:
                    raise AssertionError("failed retirement must block application startup")
                assert app._shutting_down is False
                app.startup.assert_not_awaited()
                assert system._plugins[0] is old
                assert old["instance"] is instance and old["_imports"] is imports
                assert old["_retiring"] and not old["_ready"]
                assert sys.modules[old["module_name"]] is not None
                for component, method in (
                    (app._ws_server, "stop"), (app._llm_service, "close"),
                    (app._image_cache, "close"), (app._message_handler, "close"),
                    (app._usage_recorder, "close"), (app._task_supervisor, "shutdown"),
                ):
                    getattr(component, method).assert_awaited_once()
                instance.fail = False
                await app.restart()
                assert old.get("_shutdown_done") is True
                app.startup.assert_awaited_once()
                assert app._shutting_down is False
        finally:
            instance.fail = False
            await system.shutdown_plugins()

    asyncio.run(run())


def test_cleanup_error_is_not_hidden_by_plugin_error_and_guard_is_released() -> None:
    async def run() -> None:
        plugins = SimpleNamespace(shutdown_plugins=AsyncMock(side_effect=RuntimeError("plugin failure")))
        app = _application(plugins)
        app._ws_server.stop.side_effect = ValueError("transport cleanup failure")
        with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
            try:
                await app.shutdown()
            except ValueError as exc:
                assert str(exc) == "transport cleanup failure"
            else:
                raise AssertionError("transport failure must not be replaced by plugin failure")
            assert app._shutting_down is False
            plugins.shutdown_plugins.side_effect = None
            app._ws_server.stop.side_effect = None
            await app.shutdown()
            assert plugins.shutdown_plugins.await_count == 2
            app._message_handler.close.assert_awaited_once()

    asyncio.run(run())


def test_cancelled_shutdown_releases_guard_and_concurrent_restart_is_rejected() -> None:
    async def run() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_for_shutdown():
            entered.set()
            await release.wait()

        plugins = SimpleNamespace(shutdown_plugins=AsyncMock(side_effect=wait_for_shutdown))
        app = _application(plugins)
        shutting_down = asyncio.create_task(app.shutdown())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            try:
                await app.restart()
            except RuntimeError as exc:
                assert "already in progress" in str(exc)
            else:
                raise AssertionError("concurrent restart bypassed shutdown admission")
            app.startup.assert_not_awaited()
            shutting_down.cancel()
            await asyncio.gather(shutting_down, return_exceptions=True)
            assert shutting_down.cancelled()
            assert app._shutting_down is False
            release.set()
            with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
                await app.shutdown()
            app._message_handler.close.assert_awaited_once()
        finally:
            release.set()
            if not shutting_down.done():
                shutting_down.cancel()
            await asyncio.gather(shutting_down, return_exceptions=True)

    asyncio.run(run())
