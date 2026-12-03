"""Application cleanup must survive plugin retirement failure without replacing it."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import MohobotApplication
from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.services.llm_tools import registry
from mohobot.services.task_supervisor import TaskSupervisor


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
        plugins = SimpleNamespace(close_admission=Mock(), shutdown_plugins=AsyncMock(side_effect=RuntimeError("plugin failure")))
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

        plugins = SimpleNamespace(close_admission=Mock(), shutdown_plugins=AsyncMock(side_effect=wait_for_shutdown))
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


async def _application_tool_drain_case(tmp_path: Path, outcome: str) -> None:
    name = f"application_tool_{outcome}_probe"
    tool = f"{name}_tool"
    directory = tmp_path / "plugins" / name
    directory.mkdir(parents=True)
    (directory / "main.py").write_text('''import asyncio
from mohobot.api import LLMTool, registry, tool_schema
started = asyncio.Event()
release = asyncio.Event()
class Plugin:
    closed = False
    async def on_startup(self):
        registry.register(LLMTool(tool_schema("TOOL", "probe", {}, []), self.handle))
    async def handle(self, mode="hold"):
        if mode == "check": return "accepted"
        started.set()
        while not release.is_set():
            try: await release.wait()
            except asyncio.CancelledError: pass
        return "finished"
    async def on_shutdown(self): self.closed = True
'''.replace("TOOL", tool), encoding="utf-8")
    system = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
    supervisor = TaskSupervisor()
    system.set_task_supervisor(supervisor)
    app = _application(system)
    app._task_supervisor = supervisor
    actual_shutdown = supervisor.shutdown

    async def short_shutdown():
        return await actual_shutdown(timeout=0.02)

    supervisor.shutdown = short_shutdown
    timeout = registry._owner_drain_timeout
    registry._owner_drain_timeout = 0.02 if outcome == "timeout" else 1.0
    call = stopping = None
    module = None
    try:
        assert await system.load_plugins() == 1
        old = system._plugins[0]
        instance, imports = old["instance"], old["_imports"]
        module = sys.modules[old["module_name"]]
        call = supervisor.create_task(registry.execute(tool, {}), name="held-tool", owner="events")
        await asyncio.wait_for(module.started.wait(), 1)
        with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
            stopping = asyncio.create_task(app.restart())
            if outcome == "cancel":
                async def blocked():
                    while name not in registry._inactive_owners:
                        await asyncio.sleep(0)
                await asyncio.wait_for(blocked(), 1)
                stopping.cancel()
            try:
                await stopping
            except asyncio.CancelledError:
                assert outcome == "cancel"
            except TimeoutError:
                assert outcome == "timeout"
            else:
                raise AssertionError("unfinished tool must prevent application startup")
            assert app._shutting_down is False
            app.startup.assert_not_awaited()
            assert not system._can_dispatch(old), "application retirement must keep events closed"
            assert name in registry._inactive_owners
            assert tool not in {schema["function"]["name"] for schema in registry.schemas()}
            assert "error" in json.loads(await registry.execute(tool, {"mode": "check"}))
            assert not call.done() and call in supervisor._tasks
            assert registry._owner_inflight[name] == 1
            assert system._plugins[0] is old
            assert old["instance"] is instance and old["_imports"] is imports
            assert sys.modules[old["module_name"]] is module
            assert not instance.closed
            assert app._ws_server.stop.await_count == int(outcome == "timeout")
            assert supervisor.stopping is (outcome == "timeout")
            module.release.set()
            assert await call == "finished"
            await app.restart()
            app.startup.assert_awaited_once()
            assert instance.closed and old["instance"] is None
            assert not registry._owner_inflight.get(name)
            # A newly assembled generation with the same owner is usable.
            replacement = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
            try:
                assert await replacement.load_plugins() == 1
                assert await registry.execute(tool, {"mode": "check"}) == "accepted"
            finally:
                await replacement.shutdown_plugins()
    finally:
        if module is not None:
            module.release.set()
        if call is not None:
            await asyncio.gather(call, return_exceptions=True)
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        await system.shutdown_plugins()
        await actual_shutdown(timeout=0.02)
        registry._owner_drain_timeout = timeout


def test_application_tool_drain_timeout_keeps_retired_admission_closed(tmp_path: Path) -> None:
    asyncio.run(_application_tool_drain_case(tmp_path, "timeout"))


def test_cancelled_application_tool_drain_keeps_retired_admission_closed(tmp_path: Path) -> None:
    asyncio.run(_application_tool_drain_case(tmp_path, "cancel"))


def test_application_retirement_fences_activation_while_waiting_for_lifecycle_lock(tmp_path: Path) -> None:
    async def run() -> None:
        name, tool = "application_activation_probe", "application_activation_probe_tool"
        directory = tmp_path / "plugins" / name
        directory.mkdir(parents=True)
        (directory / "main.py").write_text('''import asyncio
from mohobot.api import LLMTool, registry, tool_schema
started = asyncio.Event()
release = asyncio.Event()
class Plugin:
    async def on_startup(self):
        started.set()
        await release.wait()
        registry.register(LLMTool(tool_schema("application_activation_probe_tool", "probe", {}, []), self.handle))
    async def handle(self): return "accepted"
    async def on_shutdown(self): pass
''', encoding="utf-8")
        system = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
        activated, finish_activation = asyncio.Event(), asyncio.Event()
        activate = system._activate_plugin

        async def held_activation(meta, **kwargs):
            result = await activate(meta, **kwargs)
            activated.set()
            await finish_activation.wait()
            return result

        system._activate_plugin = held_activation
        app = _application(system)
        loading = asyncio.create_task(system.load_plugins())
        stopping = module = None
        try:
            async def startup_entered():
                while not system._plugins:
                    await asyncio.sleep(0)
                current = sys.modules[system._plugins[0]["module_name"]]
                await current.started.wait()
                return current

            module = await asyncio.wait_for(startup_entered(), 1)
            with patch("mohobot.news.tools.unregister_news_tools"), patch("mohobot.news.tools.set_news_service"):
                stopping = asyncio.create_task(app.shutdown())
                await asyncio.sleep(0)
                module.release.set()
                await asyncio.wait_for(activated.wait(), 1)
                assert not stopping.done()  # Shutdown is waiting for the lifecycle lock.
                app._ws_server.stop.assert_not_awaited()
                assert not system._can_dispatch(system._plugins[0])
                assert name in registry._inactive_owners
                assert tool not in {schema["function"]["name"] for schema in registry.schemas()}
                assert "error" in json.loads(await registry.execute(tool, {}))
                finish_activation.set()
                assert await loading == 0
                await stopping
                assert system._plugins[0]["instance"] is None
                app._ws_server.stop.assert_awaited_once()
        finally:
            if module is not None:
                module.release.set()
            finish_activation.set()
            await asyncio.gather(loading, return_exceptions=True)
            if stopping is not None:
                await asyncio.gather(stopping, return_exceptions=True)
            await system.shutdown_plugins()

    asyncio.run(run())
