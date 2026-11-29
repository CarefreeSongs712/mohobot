"""Plugin resources stay owned until hooks and tool calls really finish."""
import asyncio
import json
import sys
from pathlib import Path

from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.services.llm_tools import registry


def _write_plugin(tmp_path: Path, name: str, source: str) -> PluginSystem:
    plugins = tmp_path / "plugins"
    directory = plugins / name
    directory.mkdir(parents=True)
    (directory / "main.py").write_text(source, encoding="utf-8")
    return PluginSystem(str(plugins), str(tmp_path / "data"))


def test_full_reload_keeps_live_shutdown_owned_until_retry(tmp_path: Path) -> None:
    async def run() -> None:
        name = "retirement_hook_probe"
        system = _write_plugin(tmp_path, name, '''import asyncio
instances = []
started = asyncio.Event()
release = asyncio.Event()
class Plugin:
    def __init__(self):
        self.shutdown_calls = 0
        instances.append(self)
    async def on_shutdown(self):
        self.shutdown_calls += 1
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
''')
        system._hook_timeout = 0.02
        old = None
        module = None
        try:
            assert await system.load_plugins() == 1
            old = system._plugins[0]
            module = sys.modules[old["module_name"]]
            instance = old["instance"]
            imports = old["_imports"]
            try:
                await system.reload_plugins()
            except RuntimeError as exc:
                assert name in str(exc)
            else:
                raise AssertionError("reload replaced a plugin whose shutdown is still running")
            assert module.started.is_set()
            assert system._plugins[0] is old
            assert old["instance"] is instance
            assert old["_imports"] is imports
            assert sys.modules[old["module_name"]] is module
            assert not old["_hook_task"].done()
            assert len(module.instances) == 1
            assert old["_ready"] is False
            # The public load entry must not bypass the pending retirement.
            try:
                await system.load_plugins()
            except RuntimeError as exc:
                assert name in str(exc)
            else:
                raise AssertionError("load_plugins forgot a pending retirement")
            module.release.set()
            await old["_hook_task"]
            assert await system.reload_plugins() == 1
            assert system._plugins[0]["instance"] is not instance
            assert instance.shutdown_calls == 1
        finally:
            if module is not None:
                module.release.set()
            if old is not None and old.get("_hook_task") is not None:
                await asyncio.gather(old["_hook_task"], return_exceptions=True)
            # The replacement module owns its own release event.
            for meta in system._plugins:
                current = sys.modules.get(meta.get("module_name", ""))
                if current is not None and hasattr(current, "release"):
                    current.release.set()
            await system.shutdown_plugins()

    asyncio.run(run())


def test_failed_shutdown_blocks_full_reload_and_can_be_retried(tmp_path: Path) -> None:
    async def run() -> None:
        name = "retirement_failure_probe"
        system = _write_plugin(tmp_path, name, '''instances = []
class Plugin:
    def __init__(self):
        self.fail = True
        instances.append(self)
    async def on_shutdown(self):
        if self.fail:
            raise RuntimeError("shutdown fixture failure")
''')
        old = None
        try:
            await system.load_plugins()
            old = system._plugins[0]
            instance = old["instance"]
            module = sys.modules[old["module_name"]]
            try:
                await system.reload_plugins()
            except RuntimeError as exc:
                assert name in str(exc)
            else:
                raise AssertionError("reload ignored a failed shutdown")
            assert system._plugins[0] is old
            assert old["instance"] is instance
            assert sys.modules[old["module_name"]] is module
            assert len(module.instances) == 1
            instance.fail = False
            assert await system.reload_plugins() == 1
        finally:
            for meta in system._plugins:
                instance = meta.get("instance")
                if instance is not None:
                    instance.fail = False
            await system.shutdown_plugins()

    asyncio.run(run())


async def _tool_reload_case(tmp_path: Path, outcome: str) -> None:
    name = f"retirement_tool_{outcome}_probe"
    tool_name = f"{name}_tool"
    system = _write_plugin(tmp_path, name, '''import asyncio
from mohobot.api import LLMTool, registry, tool_schema
started = asyncio.Event()
release = asyncio.Event()
class Plugin:
    def __init__(self): self.closed = False
    async def on_startup(self):
        registry.register(LLMTool(tool_schema("retirement_tool_probe_tool", "probe", {}, []), self.handle))
    async def handle(self):
        started.set()
        await release.wait()
        return "resource_closed" if self.closed else "resource_open"
    async def on_shutdown(self): self.closed = True
'''.replace("retirement_tool_probe_tool", tool_name))
    previous_timeout = registry._owner_drain_timeout
    registry._owner_drain_timeout = 0.03 if outcome == "timeout" else 2.0
    call = None
    reload = None
    module = None
    try:
        await system.load_plugins()
        old = system._plugins[0]
        instance = old["instance"]
        module = sys.modules[old["module_name"]]
        call = asyncio.create_task(registry.execute(tool_name, {}))
        await asyncio.wait_for(module.started.wait(), timeout=1)
        reload = asyncio.create_task(system.reload_plugin(name))

        async def wait_for_drain() -> None:
            while name not in registry._inactive_owners:
                if reload.done():
                    await reload
                    raise AssertionError("reload retired the plugin before tool drain")
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_drain(), timeout=1)
        assert instance.closed is False
        assert not reload.done()
        assert "error" in json.loads(await registry.execute(tool_name, {}))
        if outcome == "complete":
            module.release.set()
            assert await call == "resource_open"
            assert await reload is True
            assert instance.closed is True
            assert system._plugins[0]["instance"] is not instance
        else:
            if outcome == "cancel":
                reload.cancel()
            try:
                await reload
            except asyncio.CancelledError:
                assert outcome == "cancel"
            except TimeoutError:
                assert outcome == "timeout"
            else:
                raise AssertionError("interrupted drain unexpectedly replaced the plugin")
            assert system._plugins[0] is old
            assert old["instance"] is instance
            assert instance.closed is False
            assert system._can_dispatch(old)
            assert name not in registry._inactive_owners
            module.release.set()
            assert await call == "resource_open"
            assert await registry.execute(tool_name, {}) == "resource_open"
    finally:
        if module is not None:
            module.release.set()
        if call is not None:
            await asyncio.gather(call, return_exceptions=True)
        if reload is not None:
            await asyncio.gather(reload, return_exceptions=True)
        registry.unregister(tool_name)
        await system.shutdown_plugins()
        registry._owner_drain_timeout = previous_timeout


def test_single_reload_drains_tool_before_closing_resource(tmp_path: Path) -> None:
    asyncio.run(_tool_reload_case(tmp_path, "complete"))


def test_single_reload_tool_drain_timeout_keeps_old_instance_usable(tmp_path: Path) -> None:
    asyncio.run(_tool_reload_case(tmp_path, "timeout"))


def test_single_reload_cancelled_drain_restores_tool_admission(tmp_path: Path) -> None:
    asyncio.run(_tool_reload_case(tmp_path, "cancel"))
