"""Review regressions for startup intent and ordinary retirement ownership."""

import asyncio
import json
import sys
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.services.llm_tools import LLMTool, registry, tool_schema
from mohobot.services.task_supervisor import TaskSupervisor


def _write(root, name, source):
    path = root / "plugins" / name / "main.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source), encoding="utf-8")
    return path


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0)


async def _finish(system, supervisor=None):
    system._hook_timeout = system._drain_timeout = 5
    try:
        await system.shutdown_plugins()
    finally:
        if supervisor is not None:
            await supervisor.shutdown()
        for meta in system._plugins:
            system._unload_plugin(meta)


_RETRY = '''
import asyncio
from mohobot.api import LLMTool, registry, tool_schema
class Plugin:
    @classmethod
    def inject_task_supervisor(cls, supervisor): cls.supervisor = supervisor
    def __init__(self):
        self.startups = 0
        self.child_entered = asyncio.Event()
        self.child_release = asyncio.Event()
        self.startup_entered = asyncio.Event()
        self.startup_release = asyncio.Event()
        self.startup_cancelled = asyncio.Event()
        self.block_retry = False
    async def on_startup(self):
        self.startups += 1
        if self.startups == 1:
            self.child = self.supervisor.create_task(self.worker(), name="review-retry-child")
            await self.child_entered.wait()
            raise RuntimeError("first startup fails")
        if self.block_retry:
            self.startup_entered.set()
            try:
                await self.startup_release.wait()
            except asyncio.CancelledError:
                self.startup_cancelled.set()
                await self.startup_release.wait()
                raise
        registry.register(LLMTool(tool_schema("TOOL_NAME", "offline", {}, []), self.handle))
    async def worker(self):
        self.child_entered.set()
        try:
            await self.child_release.wait()
        except asyncio.CancelledError:
            await self.child_release.wait()
    async def handle(self): return "old-republished"
    async def on_shutdown(self): pass
'''


async def _failed_retry(root, name):
    tool = name + "_tool"
    _write(root, name, _RETRY.replace("TOOL_NAME", tool))
    system = PluginSystem(str(root / "plugins"), str(root / "data"))
    supervisor = TaskSupervisor()
    system.set_task_supervisor(supervisor)
    system._drain_timeout = 0.02
    assert await system.load_plugins() == 0
    meta = system._plugins[0]
    instance = meta["instance"]
    with pytest.raises(TimeoutError):
        await system.startup_plugins()
    assert not instance.child.done()
    return system, supervisor, meta, instance, tool


async def _global_takeover(root, action, boundary, interruption):
    name = "review_retry_a_" + action + "_" + boundary + "_" + interruption
    system, supervisor, meta, instance, tool = await _failed_retry(root, name)
    instance.child_release.set()
    await asyncio.wait_for(instance.child, 5)
    other_name = "review_retry_z_" + action + "_" + boundary + "_" + interruption
    _write(root, other_name, "class Plugin: pass\n")
    assert await system.reload_plugin(other_name)
    other = system._plugins[-1]["instance"]
    entered, release = asyncio.Event(), asyncio.Event()
    operations = []

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()

    async def timeout(*args, **kwargs):
        entered.set()
        raise TimeoutError("review global stop timeout")

    target, attribute = {
        "ticks": (system, "stop_tick_tasks_async"),
        "owners": (supervisor, "cancel_owner"),
        "later_plugin": (other, "on_shutdown"),
    }[boundary]
    try:
        with patch.object(target, attribute, timeout if interruption == "timeout" else blocked, create=True):
            operation = asyncio.create_task(
                system.reload_plugins() if action == "reload" else system.shutdown_plugins(),
            )
            operations.append(operation)
            await asyncio.wait_for(entered.wait(), 5)
            if interruption == "cancel":
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            elif boundary == "later_plugin":
                with pytest.raises(RuntimeError, match="shutdown incomplete"):
                    await operation
            else:
                with pytest.raises(TimeoutError):
                    await operation
        release.set()
        for item in system._plugins:
            hook = item.get("_hook_task")
            if hook is not None:
                await asyncio.gather(hook, return_exceptions=True)
        await system.startup_plugins()
        assert instance.startups == 1, "global retirement resurrected an earlier retry target"
        assert not meta.get("_startup_retrying")
        assert not system._can_dispatch(meta)
        assert "error" in json.loads(await registry.execute(tool, {}))
    finally:
        instance.child_release.set()
        release.set()
        await asyncio.gather(*operations, return_exceptions=True)
        await _finish(system, supervisor)


def test_full_retirement_revokes_all_retry_intents_before_global_stops(tmp_path: Path):
    for action in ("reload", "shutdown"):
        for boundary in ("ticks", "owners", "later_plugin"):
            for interruption in ("cancel", "timeout"):
                asyncio.run(_global_takeover(
                    tmp_path / action / boundary / interruption, action, boundary, interruption,
                ))


def test_cancelled_new_startup_hook_keeps_retry_intent_until_activation(tmp_path: Path):
    async def run():
        name = "review_retry_cancelled_hook"
        system, supervisor, meta, instance, tool = await _failed_retry(tmp_path, name)
        instance.child_release.set()
        await asyncio.wait_for(instance.child, 5)
        instance.block_retry = True
        system._drain_timeout = 5
        operation = asyncio.create_task(system.startup_plugins())
        try:
            await asyncio.wait_for(instance.startup_entered.wait(), 5)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            await asyncio.wait_for(instance.startup_cancelled.wait(), 5)
            hook = meta["_hook_task"]
            assert not hook.done()
            assert instance.startups == 2
            assert not system._can_dispatch(meta)
            assert "error" in json.loads(await registry.execute(tool, {}))
            # A repeated waiter cannot replay startup until the cancelled hook exits.
            system._drain_timeout = 0.02
            with pytest.raises(TimeoutError):
                await system.startup_plugins()
            assert meta["_hook_task"] is hook and instance.startups == 2
            instance.startup_release.set()
            await asyncio.gather(hook, return_exceptions=True)
            instance.block_retry = False
            system._drain_timeout = 5
            await system.startup_plugins()
            assert meta["instance"] is instance
            assert instance.startups == 3
            assert system._can_dispatch(meta)
            assert not meta.get("_startup_retrying")
            assert await registry.execute(tool, {}) == "old-republished"
        finally:
            instance.child_release.set()
            instance.startup_release.set()
            await asyncio.gather(operation, return_exceptions=True)
            await _finish(system, supervisor)
    asyncio.run(run())


_LIVE = '''
import asyncio
from mohobot.api import LLMTool, registry, tool_schema
class Plugin:
    def __init__(self):
        self.tool_entered = asyncio.Event()
        self.tool_release = asyncio.Event()
        self.tool_cancelled = asyncio.Event()
        self.event_entered = asyncio.Event()
        self.shutdown_entered = asyncio.Event()
        self.shutdown_release = asyncio.Event()
        self.shutdown_release.set()
        self.closed = False
        self.startups = 0
    async def on_startup(self):
        self.closed = False
        self.startups += 1
        registry.register(LLMTool(tool_schema("TOOL_NAME", "offline", {}, []), self.handle))
    async def handle(self):
        self.tool_entered.set()
        try:
            await self.tool_release.wait()
        except asyncio.CancelledError:
            self.tool_cancelled.set()
            await self.tool_release.wait()
        return "closed" if self.closed else "open"
    async def on_message(self, *args):
        self.event_entered.set()
        return True, "old-event"
    async def on_shutdown(self):
        self.shutdown_entered.set()
        try:
            await self.shutdown_release.wait()
        except asyncio.CancelledError:
            await self.shutdown_release.wait()
        self.closed = True
'''


async def _live(root, name):
    tool = name + "_tool"
    path = _write(root, name, _LIVE.replace("TOOL_NAME", tool))
    system = PluginSystem(str(root / "plugins"), str(root / "data"))
    assert await system.load_plugins() == 1
    return system, system._plugins[0], tool, path


async def _dual_admission(root, action, interruption):
    name = "review_dual_" + action + "_" + interruption
    system, meta, tool, _ = await _live(root, name)
    instance = meta["instance"]
    call = asyncio.create_task(registry.execute(tool, {}))
    operations = [call]
    previous_timeout = registry._owner_drain_timeout
    try:
        await asyncio.wait_for(instance.tool_entered.wait(), 5)
        registry._owner_drain_timeout = 0.02 if interruption == "timeout" else 5
        if action == "single":
            management = system.reload_plugin(name)
        elif action == "full":
            management = system.reload_plugins()
        else:
            management = system.shutdown_plugins()
        operation = asyncio.create_task(management)
        operations.append(operation)
        await _until(lambda: name in registry._inactive_owners)
        assert not system._can_dispatch(meta), "event gate remained open during tool drain"
        assert await system.intercept("bot", object(), {}) == (False, None)
        assert not instance.event_entered.is_set()
        assert not instance.closed
        if interruption == "cancel":
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
        elif interruption == "timeout":
            with pytest.raises(TimeoutError):
                await operation
            if action != "single":
                assert instance.tool_cancelled.is_set()
        else:
            instance.tool_release.set()
            assert await call == "open"
            await operation
            assert instance.closed
            return
        assert system._can_dispatch(meta)
        assert name not in registry._inactive_owners
        assert not instance.closed
        assert await system.intercept("bot", object(), {}) == (True, "old-event")
    finally:
        instance.tool_release.set()
        instance.shutdown_release.set()
        await asyncio.gather(*operations, return_exceptions=True)
        registry._owner_drain_timeout = previous_timeout
        await _finish(system)


def test_reload_and_shutdown_close_event_gate_before_tool_drain(tmp_path: Path):
    for action in ("single", "full", "shutdown"):
        for interruption in ("complete", "cancel", "timeout"):
            asyncio.run(_dual_admission(tmp_path / action / interruption, action, interruption))


async def _teardown_rollback(root, interruption):
    name = "review_rollback_" + interruption
    system, meta, tool, path = await _live(root, name)
    instance = meta["instance"]
    instance.tool_release.set()
    instance.shutdown_release.clear()
    old_module = sys.modules[meta["module_name"]]
    imports = meta["_imports"]
    operations = []
    try:
        system._hook_timeout = 0.02 if interruption == "timeout" else 5
        operation = asyncio.create_task(system.reload_plugin(name))
        operations.append(operation)
        await asyncio.wait_for(instance.shutdown_entered.wait(), 5)
        if interruption == "cancel":
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
        else:
            with pytest.raises(TimeoutError):
                await operation
        assert meta["_imports"] is imports
        assert meta["instance"] is instance
        assert not system._can_dispatch(meta)
        hook = meta["_hook_task"]
        instance.shutdown_release.set()
        await asyncio.gather(hook, return_exceptions=True)
        system._hook_timeout = 5
        path.write_text("this is not valid Python !!!\n", encoding="utf-8")
        assert await system.reload_plugin(name) is False
        restored = system._plugins[0]
        assert restored["instance"] is instance, "retirement retry lost original rollback snapshot"
        assert restored["_imports"] is imports
        assert sys.modules[meta["module_name"]] is old_module
        assert system._can_dispatch(restored)
        assert instance.startups == 2
        assert await registry.execute(tool, {}) == "open"
        assert await system.intercept("bot", object(), {}) == (True, "old-event")
    finally:
        instance.tool_release.set()
        instance.shutdown_release.set()
        await asyncio.gather(*operations, return_exceptions=True)
        await _finish(system)


def test_bad_replacement_restores_original_after_teardown_timeout_or_cancel(tmp_path: Path):
    for interruption in ("timeout", "cancel"):
        asyncio.run(_teardown_rollback(tmp_path / interruption, interruption))


def test_first_startup_cancellation_is_retryable_after_hook_exit(tmp_path: Path):
    async def run():
        name = "review_cancel_first_startup"
        tool = name + "_tool"
        source = _LIVE.replace("TOOL_NAME", tool).replace(
            "self.startups = 0",
            "self.startups = 0\n        self.startup_entered = asyncio.Event()\n"
            "        self.startup_release = asyncio.Event()",
        ).replace(
            "self.startups += 1",
            "self.startups += 1\n        if self.startups == 1:\n"
            "            self.startup_entered.set()\n            await self.startup_release.wait()",
        )
        _write(tmp_path, name, source)
        system = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
        operation = asyncio.create_task(system.load_plugins())
        instance = None
        try:
            await _until(lambda: bool(system._plugins))
            meta = system._plugins[0]
            instance = meta["instance"]
            instance.tool_release.set()
            await asyncio.wait_for(instance.startup_entered.wait(), 5)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            hook = meta["_hook_task"]
            await asyncio.gather(hook, return_exceptions=True)
            await system.startup_plugins()
            assert meta["instance"] is instance
            assert instance.startups == 2
            assert system._can_dispatch(meta)
            assert await registry.execute(tool, {}) == "open"
        finally:
            if instance is not None:
                instance.startup_release.set()
                instance.tool_release.set()
                instance.shutdown_release.set()
            await asyncio.gather(operation, return_exceptions=True)
            await _finish(system)
    asyncio.run(run())


def test_later_management_discards_pending_reload_rollback(tmp_path: Path):
    async def run(root, action):
        name = "review_takeover_rollback_" + action
        system, meta, tool, _ = await _live(root, name)
        instance = meta["instance"]
        instance.tool_release.set()
        instance.shutdown_release.clear()
        system._hook_timeout = 0.02
        try:
            with pytest.raises(TimeoutError):
                await system.reload_plugin(name)
            assert meta.get("_reload_previous")
            hook = meta["_hook_task"]
            instance.shutdown_release.set()
            await asyncio.gather(hook, return_exceptions=True)
            system._hook_timeout = 5
            if action == "disable":
                assert await system.set_enabled(name, False)
            elif action == "unload":
                assert await system.unload_plugin(name)
            else:
                await system.shutdown_plugins()
            assert not meta.get("_reload_previous")
            await system.startup_plugins()
            assert instance.startups == 1
            assert "error" in json.loads(await registry.execute(tool, {}))
            assert all(not system._can_dispatch(item) for item in system._plugins)
        finally:
            instance.tool_release.set()
            instance.shutdown_release.set()
            await _finish(system)
    for action in ("disable", "unload", "shutdown"):
        asyncio.run(run(tmp_path / action, action))


def test_cancelled_rollback_startup_keeps_original_retry_and_tool_snapshot(tmp_path: Path):
    async def run(root, action):
        name = "review_rollback_activation_" + action
        tool, extra_tool = name + "_tool", name + "_late_tool"
        source = _LIVE.replace("TOOL_NAME", tool).replace(
            "self.startups = 0",
            "self.startups = 0\n        self.restore_entered = asyncio.Event()\n"
            "        self.restore_release = asyncio.Event()\n"
            "        self.restore_cancelled = asyncio.Event()",
        ).replace(
            "self.startups += 1",
            "self.startups += 1\n        if self.startups == 2:\n"
            "            self.restore_entered.set()\n            try:\n"
            "                await self.restore_release.wait()\n"
            "            except asyncio.CancelledError:\n"
            "                self.restore_cancelled.set()\n"
            "                await self.restore_release.wait()\n                raise",
        )
        path = _write(root, name, source)
        system = PluginSystem(str(root / "plugins"), str(root / "data"))
        assert await system.load_plugins() == 1
        meta = system._plugins[0]
        instance = meta["instance"]
        instance.tool_release.set()
        instance.shutdown_release.clear()
        # This tool was registered after startup, so replaying on_startup alone
        # cannot restore it; the predecessor's complete tool snapshot is needed.
        registry.restore_owner_tools(name, {
            extra_tool: LLMTool(tool_schema(extra_tool, "offline", {}, []), instance.handle),
        })
        system._hook_timeout = 0.02
        operations = []
        try:
            with pytest.raises(TimeoutError):
                await system.reload_plugin(name)
            instance.shutdown_release.set()
            await asyncio.gather(meta["_hook_task"], return_exceptions=True)
            path.write_text("bad replacement !!!\n", encoding="utf-8")
            system._hook_timeout = 5
            operation = asyncio.create_task(system.reload_plugin(name))
            operations.append(operation)
            await asyncio.wait_for(instance.restore_entered.wait(), 5)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            await asyncio.wait_for(instance.restore_cancelled.wait(), 5)
            restored = system._plugins[0]
            hook = restored["_hook_task"]
            assert restored["instance"] is instance and not hook.done()
            assert not system._can_dispatch(restored)
            assert "error" in json.loads(await registry.execute(extra_tool, {}))
            system._drain_timeout = 0.02
            if action == "retry":
                with pytest.raises(TimeoutError):
                    await system.startup_plugins()
            elif action == "disable":
                with pytest.raises(TimeoutError):
                    await system.set_enabled(name, False)
            elif action == "unload":
                assert not await system.unload_plugin(name)
            else:
                with pytest.raises(RuntimeError, match="shutdown incomplete"):
                    await system.shutdown_plugins()
            assert restored["_hook_task"] is hook and instance.startups == 2
            instance.restore_release.set()
            await asyncio.gather(hook, return_exceptions=True)
            system._drain_timeout = 5
            if action == "retry":
                await system.startup_plugins()
                assert restored["instance"] is instance
                assert instance.startups == 3 and system._can_dispatch(restored)
                assert not restored.get("_reload_previous")
                assert await registry.execute(tool, {}) == "open"
                assert await registry.execute(extra_tool, {}) == "open"
            else:
                if action == "disable":
                    assert await system.set_enabled(name, False)
                elif action == "unload":
                    assert await system.unload_plugin(name)
                else:
                    await system.shutdown_plugins()
                await system.startup_plugins()
                assert instance.startups == 2
                assert not restored.get("_startup_retrying")
                assert not restored.get("_reload_previous")
                assert "error" in json.loads(await registry.execute(tool, {}))
                assert "error" in json.loads(await registry.execute(extra_tool, {}))
        finally:
            instance.shutdown_release.set()
            instance.restore_release.set()
            instance.tool_release.set()
            await asyncio.gather(*operations, return_exceptions=True)
            await _finish(system)
    for action in ("retry", "disable", "unload", "shutdown"):
        asyncio.run(run(tmp_path / action, action))
