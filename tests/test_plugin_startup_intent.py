"""Later management must supersede an interrupted cold-start retry intent."""

import asyncio
import sys
from pathlib import Path
from textwrap import dedent

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.services.task_supervisor import TaskSupervisor


_PLUGIN = '''
import asyncio
class Plugin:
    @classmethod
    def inject_task_supervisor(cls, supervisor): cls.supervisor = supervisor
    def __init__(self):
        self.started = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
    async def on_startup(self):
        self.started += 1
        if self.started == 1:
            self.child = self.supervisor.create_task(self.worker(), name="intent-child")
            await self.entered.wait()
            raise RuntimeError("first startup fails")
    async def worker(self):
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
    async def on_shutdown(self): pass
'''


class _FastSupervisor(TaskSupervisor):
    async def cancel_owner_prefix(self, prefix, timeout=5):
        return await super().cancel_owner_prefix(prefix, timeout=0.02)


async def _management_supersedes_retry(root: Path, action: str):
    name = "startup_intent_" + action
    directory = root / "plugins" / name
    directory.mkdir(parents=True)
    (directory / "main.py").write_text(dedent(_PLUGIN), encoding="utf-8")
    supervisor = _FastSupervisor()
    system = PluginSystem(str(root / "plugins"), str(root / "data"))
    system.set_task_supervisor(supervisor)
    system._drain_timeout = 0.02
    assert await system.load_plugins() == 0
    meta = system._plugins[0]
    instance = meta["instance"]
    try:
        with pytest.raises(TimeoutError):
            await system.startup_plugins()
        assert meta.get("_startup_retrying") and meta.get("_retiring")
        assert not instance.child.done()
        if action == "disable":
            with pytest.raises(TimeoutError):
                await system.set_enabled(name, False)
        elif action == "unload":
            assert await system.unload_plugin(name) is False
        elif action == "reload":
            with pytest.raises(TimeoutError):
                await system.reload_plugin(name)
        else:
            with pytest.raises(RuntimeError, match="shutdown incomplete"):
                await system.shutdown_plugins()
        assert not meta.get("_startup_retrying")
        assert meta.get("_retiring") and meta.get("_imports") is not None
        instance.release.set()
        await asyncio.wait_for(instance.child, 5)
        await system.startup_plugins()
        assert instance.started == 1
        assert meta["instance"] is instance
        assert not system.list_plugins()[0]["loaded"]
    finally:
        instance.release.set()
        await asyncio.gather(instance.child, return_exceptions=True)
        system._drain_timeout = 5
        await system.shutdown_plugins()
        await supervisor.shutdown()


def test_management_takes_over_interrupted_cold_start_retry(tmp_path: Path):
    for action in ("disable", "unload", "reload", "shutdown"):
        asyncio.run(_management_supersedes_retry(tmp_path / action, action))
