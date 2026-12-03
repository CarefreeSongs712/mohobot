"""Ordinary plugin management must retain resources until both drains finish."""

import asyncio
import json
import sys
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.services.llm_tools import registry
from mohobot.services.task_supervisor import TaskSupervisor


def _write(root: Path, name: str, source: str) -> Path:
    path = root / "plugins" / name / "main.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source), encoding="utf-8")
    return path


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0)


async def _close(system, supervisor=None):
    system._hook_timeout = system._drain_timeout = 5
    try:
        await system.shutdown_plugins()
    finally:
        if supervisor is not None:
            await supervisor.shutdown()
        for meta in system._plugins:
            system._unload_plugin(meta)


_OLD = '''
class Plugin:
    def __init__(self): self.startups = 0
    async def on_startup(self): self.startups += 1
    async def on_message(self, *args): return True, "old"
'''


_FAILED_CHILD = '''
import asyncio
class Plugin:
    @classmethod
    def inject_task_supervisor(cls, supervisor): cls.supervisor = supervisor
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.closed = False
        self.effects = []
    async def on_startup(self):
        self.child = self.supervisor.create_task(self.worker(), name="failed-candidate-child")
        await self.entered.wait()
        raise RuntimeError("startup failed after acquiring child")
    async def worker(self):
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            WAIT_ON_CANCEL
            raise
        self.effects.append("late effect")
    async def on_shutdown(self): self.closed = True
'''


async def _failed_candidate_case(root, *, resistant, recovery="reload"):
    name = "management_failed_" + (recovery if resistant else "cooperative")
    path = _write(root, name, _OLD)
    supervisor = TaskSupervisor()
    system = PluginSystem(str(root / "plugins"), str(root / "data"))
    system.set_task_supervisor(supervisor)
    captured = []
    instances = []
    try:
        assert await system.load_plugins() == 1
        old_meta = system._plugins[0]
        old = old_meta["instance"]
        module_name = system._module_name(name)
        old_module = sys.modules[module_name]
        path.write_text(
            dedent(_FAILED_CHILD).replace(
                "WAIT_ON_CANCEL", "await self.release.wait()" if resistant else "pass",
            ), encoding="utf-8",
        )
        load_one = system._load_one

        def capture(*args, **kwargs):
            meta = load_one(*args, **kwargs)
            captured.append(meta)
            instances.append(meta["instance"])
            return meta

        system._drain_timeout = 0.02 if resistant else 5
        with patch.object(system, "_load_one", capture):
            if resistant:
                with pytest.raises(TimeoutError):
                    await system.reload_plugin(name)
            else:
                assert await system.reload_plugin(name) is False
        candidate = captured[0]
        instance = instances[0]
        if resistant:
            assert instance.cancelled.is_set()
            assert not instance.child.done()
            assert not instance.closed
            assert system._plugins[0] is candidate
            assert "_rollback" in candidate
            assert candidate.get("_imports") is not None
            assert sys.modules[module_name] is not old_module
            assert not system.list_plugins()[0]["loaded"]
            assert old.startups == 1
            assert await system.intercept("bot", object(), {}) == (False, None)
            child = instance.child
            await system.startup_plugins()
            assert instance.child is child
            assert system._plugins[0] is candidate and "_rollback" in candidate
            # A second management request cannot erase a failed candidate's
            # resource ownership or restore its predecessor before child exit.
            if recovery == "disable":
                with pytest.raises(TimeoutError):
                    await system.set_enabled(name, False)
            elif recovery == "shutdown":
                with pytest.raises(RuntimeError, match="shutdown incomplete"):
                    await system.shutdown_plugins()
            else:
                with pytest.raises(TimeoutError):
                    await system.reload_plugin(name)
            assert system._plugins[0] is candidate
            assert candidate.get("_imports") is not None
            assert "_rollback" in candidate
            assert old.startups == 1
            assert not system.list_plugins()[0]["loaded"]
            instance.release.set()
            await asyncio.gather(instance.child, return_exceptions=True)
            system._drain_timeout = 5
            if recovery == "disable":
                assert await system.set_enabled(name, False)
                assert not system.list_plugins()[0]["loaded"]
                assert system._load_state()[name]["enabled"] is False
            elif recovery == "shutdown":
                await system.shutdown_plugins()
                assert not system.list_plugins()[0]["loaded"]
            else:
                # The saved old generation is sufficient even if disk changed.
                path.unlink()
                assert await system.reload_plugin(name) is False
        assert instance.closed
        assert instance.child.done()
        assert instance.effects == []
        if recovery == "reload" or not resistant:
            assert system._plugins[0]["instance"] is old
            assert old.startups == 2
            assert sys.modules[module_name] is old_module
            assert await system.intercept("bot", object(), {}) == (True, "old")
    finally:
        for instance in instances:
            if instance is not None and hasattr(instance, "release"):
                instance.release.set()
        await _close(system, supervisor)


def test_failed_reload_retires_child_before_restoring_old_instance(tmp_path: Path):
    asyncio.run(_failed_candidate_case(tmp_path, resistant=False))


def test_failed_reload_keeps_candidate_owned_until_cleanup_retry(tmp_path: Path):
    for recovery in ("reload", "disable", "shutdown"):
        asyncio.run(_failed_candidate_case(tmp_path / recovery, resistant=True, recovery=recovery))


def test_cold_startup_retry_drains_failed_attempt_before_reusing_instance(tmp_path: Path):
    async def run():
        name = "management_cold_startup_retry"
        tool = name + "_tool"
        source = '''
import asyncio
from mohobot.api import LLMTool, registry, tool_schema
class Plugin:
    @classmethod
    def inject_task_supervisor(cls, supervisor): cls.supervisor = supervisor
    def __init__(self):
        self.attempts = 0
        self.children = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.shutdowns = 0
        registry.register(LLMTool(tool_schema("TOOL_NAME", "offline", {}, []), self.handle))
    async def on_startup(self):
        assert registry.contains("TOOL_NAME"), "constructor tool lost during retry"
        self.attempts += 1
        self.closed = False
        if self.attempts == 1:
            self.children.append(self.supervisor.create_task(self.worker(), name="cold-failed-child"))
            await self.entered.wait()
            raise RuntimeError("cold startup acquired child then failed")
    async def worker(self):
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
            raise
    def handle(self): return str(self.attempts) + (":closed" if self.closed else ":open")
    async def on_shutdown(self):
        self.shutdowns += 1
        self.closed = True
'''.replace("TOOL_NAME", tool)
        _write(tmp_path, name, source)
        system = PluginSystem(str(tmp_path / "plugins"), str(tmp_path / "data"))
        supervisor = TaskSupervisor()
        system.set_task_supervisor(supervisor)
        instance = None
        try:
            assert await system.load_plugins() == 0
            meta = system._plugins[0]
            instance = meta["instance"]
            imports = meta["_imports"]
            system._drain_timeout = 0.02
            for _ in range(2):
                with pytest.raises(TimeoutError):
                    await system.startup_plugins()
                assert meta["instance"] is instance
                assert meta["_imports"] is imports
                assert instance.attempts == 1
                assert len(instance.children) == 1
                assert not instance.children[0].done()
                assert not system.list_plugins()[0]["loaded"]
                assert "error" in json.loads(await registry.execute(tool, {}))
            instance.release.set()
            await asyncio.gather(*instance.children, return_exceptions=True)
            system._drain_timeout = 5
            await system.startup_plugins()
            assert meta["instance"] is instance
            assert meta["_imports"] is imports
            assert instance.attempts == 2 and instance.shutdowns == 1
            assert len(instance.children) == 1
            assert system.list_plugins()[0]["loaded"]
            assert await registry.execute(tool, {}) == "2:open"
        finally:
            if instance is not None:
                instance.release.set()
            await _close(system, supervisor)
    asyncio.run(run())


_TOOL = '''
import asyncio
from mohobot.api import LLMTool, registry, tool_schema
class Plugin:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.event_entered = asyncio.Event()
        self.event_release = asyncio.Event()
        self.shutdown_entered = asyncio.Event()
        self.shutdown_release = asyncio.Event()
        self.shutdown_cancelled = asyncio.Event()
        self.shutdown_release.set()
        self.closed = False
    async def on_startup(self):
        registry.register(LLMTool(tool_schema("TOOL_NAME", "offline", {}, []), self.handle))
    async def handle(self):
        self.entered.set()
        await self.release.wait()
        return "closed" if self.closed else "open"
    async def on_message(self, *args):
        self.event_entered.set()
        await self.event_release.wait()
        return True, "event"
    async def on_shutdown(self):
        self.shutdown_entered.set()
        try:
            await self.shutdown_release.wait()
        except asyncio.CancelledError:
            self.shutdown_cancelled.set()
            await self.shutdown_release.wait()
            raise
        self.closed = True
'''


async def _tool_fixture(root, name):
    tool = name + "_tool"
    _write(root, name, _TOOL.replace("TOOL_NAME", tool))
    system = PluginSystem(str(root / "plugins"), str(root / "data"))
    assert await system.load_plugins() == 1
    return system, system._plugins[0]["instance"], tool


def _tool_names():
    return {schema["function"]["name"] for schema in registry.schemas()}


async def _finish_fixture(system, instance, operations):
    instance.release.set()
    instance.event_release.set()
    instance.shutdown_release.set()
    await asyncio.gather(*operations, return_exceptions=True)
    await _close(system)


def test_disable_drains_tool_before_resource_shutdown(tmp_path: Path):
    async def run():
        name = "management_disable_tool"
        system, instance, tool = await _tool_fixture(tmp_path, name)
        call = asyncio.create_task(registry.execute(tool, {}))
        operations = [call]
        try:
            await asyncio.wait_for(instance.entered.wait(), 5)
            disable = asyncio.create_task(system.set_enabled(name, False))
            operations.append(disable)
            await _until(lambda: name in registry._inactive_owners)
            assert not disable.done()
            assert not instance.closed
            assert tool not in _tool_names()
            assert "error" in json.loads(await registry.execute(tool, {}))
            instance.release.set()
            assert await call == "open"
            assert await disable
            assert instance.closed
            assert registry._owner_inflight.get(name, 0) == 0
            assert not system.list_plugins()[0]["loaded"]
            assert system._load_state()[name]["enabled"] is False
        finally:
            await _finish_fixture(system, instance, operations)
    asyncio.run(run())


def test_disable_blocks_both_admissions_and_waits_for_both_drains(tmp_path: Path):
    async def run():
        name = "management_dual_drain"
        system, instance, tool = await _tool_fixture(tmp_path, name)
        call = asyncio.create_task(registry.execute(tool, {}))
        event = asyncio.create_task(system.intercept("bot", object(), {}))
        operations = [call, event]
        try:
            await asyncio.wait_for(instance.entered.wait(), 5)
            await asyncio.wait_for(instance.event_entered.wait(), 5)
            disable = asyncio.create_task(system.set_enabled(name, False))
            operations.append(disable)
            await _until(lambda: name in registry._inactive_owners)
            assert not system.list_plugins()[0]["loaded"]
            assert "error" in json.loads(await registry.execute(tool, {}))
            assert await system.intercept("bot", object(), {}) == (False, None)
            instance.release.set()
            assert await call == "open"
            assert not disable.done()
            assert not instance.closed
            assert not event.done()
            instance.event_release.set()
            assert await event == (True, "event")
            assert await disable
            assert instance.closed
        finally:
            await _finish_fixture(system, instance, operations)
    asyncio.run(run())


async def _disable_admission_failure(root, boundary, interruption):
    name = "management_" + boundary + "_" + interruption
    system, instance, tool = await _tool_fixture(root, name)
    operations = []
    try:
        if boundary == "tool":
            active = asyncio.create_task(registry.execute(tool, {}))
            await asyncio.wait_for(instance.entered.wait(), 5)
        else:
            active = asyncio.create_task(system.intercept("bot", object(), {}))
            await asyncio.wait_for(instance.event_entered.wait(), 5)
        operations.append(active)
        system._drain_timeout = 0.02 if interruption == "timeout" else 5
        with patch.object(registry, "_owner_drain_timeout", 0.02 if interruption == "timeout" else 5):
            disable = asyncio.create_task(system.set_enabled(name, False))
            operations.append(disable)
            if interruption == "cancel":
                await _until(lambda: name in registry._inactive_owners)
                if boundary == "event":
                    await _until(lambda: not system._plugins[0].get("_ready", True))
                disable.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await disable
            else:
                with pytest.raises(TimeoutError):
                    await disable
        assert not instance.closed
        assert not system._plugins[0].get("_retiring")
        assert system.list_plugins()[0]["loaded"]
        assert tool in _tool_names()
        assert name not in registry._inactive_owners
        instance.release.set()
        instance.event_release.set()
        assert await active == ("open" if boundary == "tool" else (True, "event"))
        assert await system.intercept("bot", object(), {}) == (True, "event")
        assert await registry.execute(tool, {}) == "open"
        assert system._load_state().get(name, {}).get("enabled", True)
        assert await system.set_enabled(name, False)
    finally:
        await _finish_fixture(system, instance, operations)


def test_disable_tool_drain_timeout_or_cancel_restores_admission(tmp_path: Path):
    for interruption in ("timeout", "cancel"):
        asyncio.run(_disable_admission_failure(tmp_path / interruption, "tool", interruption))


def test_disable_event_drain_timeout_or_cancel_restores_tools(tmp_path: Path):
    for interruption in ("timeout", "cancel"):
        asyncio.run(_disable_admission_failure(tmp_path / interruption, "event", interruption))


def test_disable_retirement_interruption_keeps_tools_blocked_until_retry(tmp_path: Path):
    async def run(root, interruption):
        name = "management_retirement_" + interruption
        system, instance, tool = await _tool_fixture(root, name)
        instance.release.set()
        instance.shutdown_release.clear()
        system._hook_timeout = 0.02 if interruption == "timeout" else 5
        operations = []
        try:
            disable = asyncio.create_task(system.set_enabled(name, False))
            operations.append(disable)
            await asyncio.wait_for(instance.shutdown_entered.wait(), 5)
            if interruption == "cancel":
                disable.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await disable
            else:
                with pytest.raises(TimeoutError):
                    await disable
            await asyncio.wait_for(instance.shutdown_cancelled.wait(), 5)
            meta = system._plugins[0]
            assert meta.get("_retiring")
            assert not system.list_plugins()[0]["loaded"]
            assert meta.get("_imports") is not None
            assert not instance.closed
            assert tool not in _tool_names()
            assert "error" in json.loads(await registry.execute(tool, {}))
            assert await system.intercept("bot", object(), {}) == (False, None)
            hook = meta["_hook_task"]
            # Cancelling another management waiter must neither lose the
            # already-retiring hook nor reopen tool/event admission.
            system._hook_timeout = 5
            retry = asyncio.create_task(system.set_enabled(name, False))
            operations.append(retry)
            await asyncio.sleep(0)
            retry.cancel()
            with pytest.raises(asyncio.CancelledError):
                await retry
            assert meta["_hook_task"] is hook and not hook.done()
            assert meta.get("_imports") is not None
            assert tool not in _tool_names()
            assert not system.list_plugins()[0]["loaded"]
            instance.shutdown_release.set()
            await asyncio.gather(hook, return_exceptions=True)
            system._hook_timeout = 5
            assert await system.set_enabled(name, False)
            assert instance.closed
            assert system._load_state()[name]["enabled"] is False
            assert not registry.contains(tool)
        finally:
            await _finish_fixture(system, instance, operations)
    for interruption in ("timeout", "cancel"):
        asyncio.run(run(tmp_path / interruption, interruption))
