"""Market mutation owns hooks, tools, and mutable files until commit."""
import asyncio
import json
import sys
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from mohobot.interceptors.plugin_system import PluginSystem
from mohobot.plugin_market import journal
from mohobot.plugins.manifest import parse_manifest
from mohobot.plugins.sources import save_source
from mohobot.services.llm_tools import LLMTool, registry, tool_schema

OLD = {"schema_version": 1, "version": "1.0.0"}
NEW = {"schema_version": 1, "version": "2.0.0"}


def _package(path, name, version, source, schema=None):
    path.mkdir(parents=True)
    (path / "main.py").write_text(dedent(source), encoding="utf-8")
    (path / "metadata.yaml").write_text(
        f"name: {name}\nauthor: TestFixture\ndisplay_name: Offline fence fixture\nversion: {version}\n"
        f"description: offline\nrepo: https://github.com/TestFixture/{name}\n"
        "license: MIT\napi_version: 1\n", encoding="utf-8",
    )
    if schema is not None:
        (path / "_conf_schema.json").write_text(json.dumps(schema), encoding="utf-8")
    return parse_manifest(path / "metadata.yaml")


async def _fixture(tmp_path, name, source):
    data = tmp_path / "data"
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    _package(data / "plugins" / name, name, "1.0.0", source)
    await save_source(data, name, OLD)
    system = PluginSystem(str(builtin), str(data))
    await system.load_plugins()
    return data, system


async def _replace(data, system, name, source, *, expect_installed=True, schema=None):
    candidate = data / "plugins" / (".candidate-" + name)
    manifest = _package(candidate, name, "2.0.0", source, schema)
    async def recheck():
        return None
    return await system.replace_market_plugin(
        manifest, candidate, NEW, expect_installed=expect_installed, recheck=recheck,
    )


async def _close(system):
    try:
        await system.shutdown_plugins()
    finally:
        for meta in system._plugins:
            system._unload_plugin(meta)


_ATOMIC_CONFIG = '''
from pathlib import Path
class Plugin:
    @classmethod
    def inject_data_dir(cls, path):
        cls.data_dir = Path(path)
    async def on_shutdown(self):
        target = self.data_dir / "plugins_config" / "NAME.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".pending")
        temporary.write_text('{"last_shutdown": true}', encoding="utf-8")
        temporary.replace(target)
'''


def test_uninstall_stamps_config_after_atomic_shutdown_save(tmp_path: Path):
    async def run():
        name = "fence_atomic_config"
        data, system = await _fixture(tmp_path, name, _ATOMIC_CONFIG.replace("NAME", name))
        config = data / "plugins_config" / f"{name}.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{"before": true}', encoding="utf-8")
        try:
            recycle, _ = await system.uninstall_market_plugin(name, delete_config=True, delete_data=True)
            assert recycle.is_dir()
            assert not config.exists()
            assert system._market_recovery is None
            await journal.MarketJournal(data, data / "plugins").recover()
        finally:
            await _close(system)
    asyncio.run(run())


def test_interrupted_uninstall_cold_recovery_keeps_final_config(tmp_path: Path):
    class Interrupted(BaseException):
        pass

    async def run():
        name = "fence_cold_config"
        data, system = await _fixture(tmp_path, name, _ATOMIC_CONFIG.replace("NAME", name))
        config = data / "plugins_config" / f"{name}.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{"before": true}', encoding="utf-8")
        move = journal._move
        crashed = False

        def interrupt(source, destination):
            nonlocal crashed
            move(source, destination)
            if source == data / "plugins" / name and not crashed:
                crashed = True
                raise Interrupted()

        cold = None
        try:
            with patch.object(journal, "_move", interrupt):
                try:
                    await system.uninstall_market_plugin(name, delete_config=True, delete_data=True)
                except Interrupted:
                    pass
            assert crashed
            system._market_recovery = None
            await journal.MarketJournal(data, data / "plugins").recover()
            cold = PluginSystem(str(tmp_path / "builtin"), str(data))
            assert await cold.load_plugins() == 1
            assert json.loads(config.read_text(encoding="utf-8")) == {"last_shutdown": True}
            assert cold._can_dispatch(cold._market_meta(name))
            assert not list((data / "plugins" / ".market-journal").iterdir())
        finally:
            system._market_recovery = None
            if cold is not None:
                await _close(cold)
            await _close(system)
    asyncio.run(run())


_STARTUP_GATE = '''
import asyncio
entered = asyncio.Event()
release = asyncio.Event()
exited = asyncio.Event()
class Plugin:
    async def on_startup(self):
        entered.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        exited.set()
'''


def test_market_rollback_waits_for_cancel_resistant_candidate_startup(tmp_path: Path):
    async def run():
        name = "fence_startup_owner"
        data, system = await _fixture(tmp_path, name, "class Plugin: pass\n")
        system._hook_timeout = 0.02
        system._drain_timeout = 0.02
        operation = asyncio.create_task(_replace(data, system, name, _STARTUP_GATE))
        candidate = module = None
        try:
            async with asyncio.timeout(1):
                while True:
                    candidate = system._market_recovery.candidate if system._market_recovery else None
                    module = sys.modules.get(system._module_name(name))
                    if candidate is not None and module is not None and hasattr(module, "entered"):
                        await module.entered.wait()
                        break
                    await asyncio.sleep(0)
            hook = candidate["_hook_task"]
            try:
                await operation
            except Exception as exc:
                assert isinstance(exc, journal.MarketRecoveryError), str(exc)
            else:
                raise AssertionError("market rollback claimed completion with startup still alive")
            assert not hook.done()
            assert system._market_recovery is not None
            assert system._market_recovery.candidate is candidate
            assert not system._can_dispatch(system._market_meta(name))
            module.release.set()
            await hook
            assert await system.reload_plugin(name)
            assert system._can_dispatch(system._market_meta(name))
            assert system._market_recovery is None
        finally:
            if module is not None and hasattr(module, "release"):
                module.release.set()
            await asyncio.gather(operation, return_exceptions=True)
            if candidate is not None and candidate.get("_hook_task") is not None:
                await asyncio.gather(candidate["_hook_task"], return_exceptions=True)
            await _close(system)
    asyncio.run(run())


_TOOL = '''
import asyncio
from mohobot.api import LLMTool, registry, tool_schema
entered = asyncio.Event()
release = asyncio.Event()
class Plugin:
    def __init__(self): self.closed = False
    async def on_startup(self):
        registry.register(LLMTool(tool_schema("TOOL", "offline", {}, []), self.handle))
    async def handle(self):
        entered.set()
        await release.wait()
        return "closed" if self.closed else "open"
    async def on_shutdown(self): self.closed = True
'''


def test_market_uninstall_drains_inflight_llm_tool_before_closing(tmp_path: Path):
    async def run():
        name = "fence_market_tools"
        tool = name + "_tool"
        data, system = await _fixture(tmp_path, name, _TOOL.replace("TOOL", tool))
        old = system._market_meta(name)["instance"]
        module = sys.modules[system._module_name(name)]
        call = asyncio.create_task(registry.execute(tool, {}))
        uninstall = None
        try:
            await module.entered.wait()
            uninstall = asyncio.create_task(system.uninstall_market_plugin(name, delete_config=False, delete_data=False))
            async with asyncio.timeout(1):
                while name not in registry._inactive_owners:
                    await asyncio.sleep(0)
            assert not uninstall.done()
            assert not old.closed
            assert not system._can_dispatch(system._market_meta(name))
            assert "error" in json.loads(await registry.execute(tool, {}))
            module.release.set()
            assert await call == "open"
            await uninstall
            assert old.closed
        finally:
            module.release.set()
            await asyncio.gather(call, *([uninstall] if uninstall is not None else []), return_exceptions=True)
            await _close(system)
    asyncio.run(run())


async def _publication_case(tmp_path, fail):
    name = "fence_publish_" + ("failure" if fail else "success")
    tool = name + "_tool"
    old_code = _TOOL.replace("TOOL", tool).replace('await release.wait()', 'return "old"')
    data, system = await _fixture(tmp_path, name, old_code)
    entered = asyncio.Event()
    release = asyncio.Event()
    commit = journal.MarketOperation.commit

    async def gated(operation):
        entered.set()
        await release.wait()
        if fail:
            raise OSError("fixture commit failure")
        return await commit(operation)

    operation = None
    try:
        with patch.object(journal.MarketOperation, "commit", gated):
            operation = asyncio.create_task(_replace(data, system, name, _TOOL.replace("TOOL", tool)))
            await entered.wait()
            assert not registry.contains(tool), "candidate tool visible before disk commit"
            assert "error" in json.loads(await registry.execute(tool, {}))
            assert all(s["function"]["name"] != tool for s in registry.schemas())
            try:
                registry.register(LLMTool(tool_schema(tool, "collision", {}, []), lambda: "collision"))
            except ValueError:
                pass
            else:
                raise AssertionError("unpublished candidate tool name was not reserved")
            release.set()
            if fail:
                try:
                    await operation
                except OSError:
                    pass
                else:
                    raise AssertionError("fixture commit failure was hidden")
                assert registry.contains(tool)
                assert await registry.execute(tool, {}) == "old"
            else:
                await operation
                assert registry.contains(tool)
                sys.modules[system._module_name(name)].release.set()
                assert await registry.execute(tool, {}) == "open"
    finally:
        release.set()
        if operation is not None:
            await asyncio.gather(operation, return_exceptions=True)
        await _close(system)


def test_candidate_tools_hidden_until_disk_commit(tmp_path: Path):
    asyncio.run(_publication_case(tmp_path, False))


def test_failed_market_commit_never_publishes_candidate_tools(tmp_path: Path):
    asyncio.run(_publication_case(tmp_path, True))


def test_market_first_install_keeps_cancel_resistant_startup_owned(tmp_path: Path):
    async def run():
        name = "fence_first_startup"
        data = tmp_path / "data"
        builtin = tmp_path / "builtin"
        builtin.mkdir()
        system = PluginSystem(str(builtin), str(data))
        await system.load_plugins()
        system._hook_timeout = system._drain_timeout = 0.02
        operation = asyncio.create_task(_replace(data, system, name, _STARTUP_GATE, expect_installed=False))
        candidate = module = None
        try:
            async with asyncio.timeout(1):
                while True:
                    candidate = system._market_recovery.candidate if system._market_recovery else None
                    module = sys.modules.get(system._module_name(name))
                    if candidate is not None and module is not None and hasattr(module, "entered"):
                        await module.entered.wait()
                        break
                    await asyncio.sleep(0)
            hook = candidate["_hook_task"]
            try:
                await operation
            except journal.MarketRecoveryError:
                pass
            else:
                raise AssertionError("first install discarded a live failed startup")
            assert not hook.done()
            assert system._market_recovery.candidate is candidate
            assert not system._can_dispatch(system._market_meta(name))
            module.release.set()
            await hook
            assert not await system.reload_plugin(name)
            assert system._market_recovery is None
            assert system._market_meta(name) is None
        finally:
            if module is not None and hasattr(module, "release"):
                module.release.set()
            await asyncio.gather(operation, return_exceptions=True)
            if candidate is not None and candidate.get("_hook_task") is not None:
                await asyncio.gather(candidate["_hook_task"], return_exceptions=True)
            await _close(system)
    asyncio.run(run())


async def _atomic_candidate_config_case(tmp_path, crash):
    class Interrupted(BaseException):
        pass

    name = "fence_candidate_config_" + ("cold" if crash else "live")
    data, system = await _fixture(tmp_path, name, "class Plugin: pass\n")
    source = _ATOMIC_CONFIG.replace("NAME", name).replace("on_shutdown", "on_startup")
    schema = {"last_shutdown": {"type": "bool", "default": False}}
    config = data / "plugins_config" / f"{name}.json"
    cold = None

    async def interrupt_commit(operation):
        raise Interrupted()

    try:
        if crash:
            with patch.object(journal.MarketOperation, "commit", interrupt_commit):
                try:
                    await _replace(data, system, name, source, schema=schema)
                except Interrupted:
                    pass
                else:
                    raise AssertionError("cold interruption was not reached")
            candidate = system._market_recovery.candidate
            assert json.loads(config.read_text(encoding="utf-8")) == {"last_shutdown": True}
            # A process exit loses Python objects, not user configuration. Keep
            # only the journal/files as the startup recovery would observe.
            system._unload_plugin(candidate)
            registry.unregister_owner(name)
            system._market_recovery = None
            await journal.MarketJournal(data, data / "plugins").recover()
            cold = PluginSystem(str(tmp_path / "builtin"), str(data))
            assert await cold.load_plugins() == 1
            assert json.loads(config.read_text(encoding="utf-8")) == {"last_shutdown": True}
            assert await _replace(data, cold, name, source, schema=schema)
            assert cold._market_recovery is None
        else:
            await _replace(data, system, name, source, schema=schema)
            assert system._market_recovery is None
        assert json.loads(config.read_text(encoding="utf-8")) == {"last_shutdown": True}
    finally:
        if cold is not None:
            await _close(cold)
        await _close(system)


def test_candidate_atomic_config_save_does_not_invalidate_journal(tmp_path: Path):
    asyncio.run(_atomic_candidate_config_case(tmp_path, False))


def test_candidate_saved_config_survives_code_cold_rollback_and_retry(tmp_path: Path):
    asyncio.run(_atomic_candidate_config_case(tmp_path, True))


def test_first_install_config_seed_is_post_commit_and_never_overwrites(tmp_path: Path):
    async def run(exists):
        name = "fence_defaults_" + str(int(exists))
        root = tmp_path / name
        data = root / "data"
        builtin = root / "builtin"
        builtin.mkdir(parents=True)
        config = data / "plugins_config" / f"{name}.json"
        original = '{ "value": 42, "private_option": true }\n'
        if exists:
            config.parent.mkdir(parents=True)
            config.write_text(original, encoding="utf-8", newline="")
        system = PluginSystem(str(builtin), str(data))
        await system.load_plugins()
        source = '''
from pathlib import Path
class Plugin:
    @classmethod
    def inject_data_dir(cls, path): cls.data = Path(path)
    async def on_startup(self):
        self.config_existed_during_startup = (self.data / "plugins_config" / "NAME.json").exists()
        self.value_during_startup = self.plugin_config["value"]
'''.replace("NAME", name)
        schema = {"value": {"type": "int", "default": 7}}
        try:
            await _replace(data, system, name, source, expect_installed=False, schema=schema)
            instance = system._market_meta(name)["instance"]
            assert instance.config_existed_during_startup is exists
            assert instance.value_during_startup == (42 if exists else 7)
            if exists:
                assert config.read_bytes() == original.encode("utf-8")
            else:
                assert json.loads(config.read_text(encoding="utf-8")) == {"value": 7}
        finally:
            await _close(system)
    asyncio.run(run(False))
    asyncio.run(run(True))
