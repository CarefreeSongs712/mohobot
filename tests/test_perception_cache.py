"""Perception group-name cache bounds and lifecycle, with fake time and WS only."""

import asyncio
import importlib.util
import inspect
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def monotonic(self):
        return self.now

    def time(self):
        raise AssertionError("cache expiry must use monotonic time")


class CountingCache(OrderedDict):
    def __init__(self):
        super().__init__()
        self.scans = 0

    def items(self):
        self.scans += 1
        return super().items()


class FakeWS:
    def __init__(self, response=None):
        self.response = response
        self.calls = []

    async def send_to_bot(self, bot_id, action, params, wait_response=False, timeout=5.0):
        assert action == "get_group_info"
        assert wait_response is True and timeout == 5.0
        assert isinstance(params["group_id"], str)
        self.calls.append((bot_id, params["group_id"]))
        result = self.response(params["group_id"]) if callable(self.response) else self.response
        if isinstance(result, Exception):
            raise result
        return result


class HeldWS(FakeWS):
    def __init__(self, response):
        super().__init__(response)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send_to_bot(self, *args, **kwargs):
        self.started.set()
        await self.release.wait()
        return await super().send_to_bot(*args, **kwargs)


def success(name="测试群"):
    return {"status": "ok", "retcode": 0, "data": {"group_name": name}}


def make_plugin(response=None):
    spec = importlib.util.spec_from_file_location(
        "perception_cache_test_plugin", Path(__file__).resolve().parents[1] / "plugins/perception/main.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Cache tests do not import optional calendars or touch plugin configuration files.
    mod._load_calendar_deps = lambda: None
    clock = FakeClock()
    mod.time = clock
    inst = mod.Plugin()
    ws = FakeWS(response)
    inst._ws_server = ws
    return mod, inst, clock, ws


def private_event():
    from mohobot.models.onebot import PrivateMessageEvent, Sender

    return PrivateMessageEvent(
        time=0, self_id=1000, post_type="message", message_type="private",
        message_id=1, user_id=2001, sender=Sender(user_id=2001),
        message=[{"type": "text", "data": {"text": "hi"}}],
    )


async def test_success_hit_and_exact_refresh_without_extending_ttl():
    _, inst, clock, ws = make_plugin(success(" 测试群 "))
    clock.now = 1000.0
    assert await inst._group_name("bot_a", 123) == "测试群"
    assert inst._group_name_cache["123"] == ("测试群", 1600.0)
    clock.now = 1599.999
    ws.response = success("新群名")
    assert await inst._group_name("bot_b", "123") == "测试群"
    assert len(ws.calls) == 1
    assert inst._group_name_cache["123"][1] == 1600.0
    clock.now = 1600.0
    assert await inst._group_name("bot_a", 123) == "新群名"
    assert len(ws.calls) == 2
    assert inst._group_name_cache["123"] == ("新群名", 2200.0)


async def test_empty_failed_and_exception_negative_cache_refresh_at_60s():
    for response in (
        None, {}, success("  "), {"status": "failed", "retcode": 1},
        {"status": "ok", "retcode": 1, "data": {"group_name": "不可用"}},
        RuntimeError("fake WS failure"),
    ):
        _, inst, clock, ws = make_plugin(response)
        assert await inst._group_name("bot", 123) is None
        assert inst._group_name_cache["123"] == ("", 60.0)
        clock.now = 59.999
        ws.response = success("恢复群名")
        assert await inst._group_name("bot", 123) is None
        assert len(ws.calls) == 1
        assert inst._group_name_cache["123"][1] == 60.0
        clock.now = 60.0
        assert await inst._group_name("bot", 123) == "恢复群名"
        assert len(ws.calls) == 2
        assert inst._group_name_cache["123"] == ("恢复群名", 660.0)


async def test_cache_ttl_starts_after_network_response():
    _, inst, clock, _ = make_plugin()
    ws = HeldWS(success())
    inst._ws_server = ws
    task = asyncio.create_task(inst._group_name("bot", 123))
    try:
        await asyncio.wait_for(ws.started.wait(), timeout=2.0)
        clock.now = 5.0
        ws.release.set()
        assert await task == "测试群"
        assert inst._group_name_cache["123"][1] == 605.0
    finally:
        ws.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_missing_ws_does_not_cache_a_result():
    _, inst, _, _ = make_plugin()
    inst._ws_server = None
    assert await inst._group_name("bot", 123) is None
    assert not inst._group_name_cache


async def test_expired_requested_key_removed_between_full_prunes():
    _, inst, clock, ws = make_plugin(success())
    inst._group_name_cache = CountingCache()
    await inst._group_name("bot", "live")
    clock.now = 10.0
    ws.response = None
    await inst._group_name("bot", "negative")
    clock.now = 60.0
    await inst._group_name("bot", "live")
    assert inst._group_name_cache.scans == 2
    assert "negative" in inst._group_name_cache
    clock.now = 70.0
    held = HeldWS(success("刷新群名"))
    inst._ws_server = held
    task = asyncio.create_task(inst._group_name("bot", "negative"))
    try:
        await asyncio.wait_for(held.started.wait(), timeout=2.0)
        assert "negative" not in inst._group_name_cache
        assert inst._group_name_cache.scans == 2
        held.release.set()
        assert await task == "刷新群名"
    finally:
        held.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_cold_expiry_sweep_cadence_and_live_hit_preserved():
    _, inst, clock, ws = make_plugin(None)
    inst._group_name_cache = CountingCache()
    await inst._group_name("bot", "cold_a")
    await inst._group_name("bot", "cold_b")
    clock.now = 1.0
    ws.response = success("活跃群")
    await inst._group_name("bot", "live")
    clock.now = 59.999
    assert await inst._group_name("bot", "live") == "活跃群"
    assert inst._group_name_cache.scans == 1
    clock.now = 60.0
    assert await inst._group_name("bot", "live") == "活跃群"
    assert list(inst._group_name_cache) == ["live"]
    assert inst._group_name_cache.scans == 2
    assert len(ws.calls) == 3
    for moment in (60.0, 61.0, 119.999):
        clock.now = moment
        assert await inst._group_name("bot", "live") == "活跃群"
    assert inst._group_name_cache.scans == 2
    clock.now = 120.0
    await inst._group_name("bot", "live")
    assert inst._group_name_cache.scans == 3
    assert inst._group_name_cache["live"][1] == 601.0


async def check_bounds_and_cold_pruning(count):
    def response(gid):
        kind = int(gid) % 3
        if kind == 0:
            return success(f"群{gid}")
        if kind == 1:
            return None
        return RuntimeError("fake bounded failure")

    mod, inst, clock, ws = make_plugin(response)
    # Suppress only this fresh module's debug logger during synthetic 10k failures.
    mod.logger = SimpleNamespace(debug=lambda *_args: None)
    inst._group_name_cache = CountingCache()
    for group_id in range(count):
        name = await inst._group_name("bot", group_id)
        assert name == (f"群{group_id}" if group_id % 3 == 0 else None)
        assert len(inst._group_name_cache) == min(group_id + 1, 4096)
    assert len(ws.calls) == count
    assert list(inst._group_name_cache) == [str(gid) for gid in range(max(0, count - 4096), count)]
    assert inst._group_name_cache.scans == 1
    clock.now = 601.0
    ws.response = success("新群")
    assert await inst._group_name("bot", "fresh") == "新群"
    assert list(inst._group_name_cache) == ["fresh"]
    assert inst._group_name_cache.scans == 2


async def test_cache_bounds_1k_and_expired_cold_pruning():
    await check_bounds_and_cold_pruning(1000)


async def test_cache_bounds_5k_and_expired_cold_pruning():
    await check_bounds_and_cold_pruning(5000)


async def test_cache_bounds_10k_and_expired_cold_pruning():
    await check_bounds_and_cold_pruning(10000)


async def test_lru_hit_updates_order_but_not_ttl_for_success_and_negative():
    _, inst, clock, ws = make_plugin(lambda gid: None if gid == "1" else success())
    for gid in range(4096):
        await inst._group_name("bot", gid)
    original = {gid: inst._group_name_cache[gid] for gid in ("0", "1")}
    clock.now = 30.0
    assert await inst._group_name("bot", 0) == "测试群"
    assert await inst._group_name("bot", 1) is None
    assert len(ws.calls) == 4096
    assert list(inst._group_name_cache)[-2:] == ["0", "1"]
    await inst._group_name("bot", 4096)
    assert len(inst._group_name_cache) == 4096
    assert "2" not in inst._group_name_cache
    assert "0" in inst._group_name_cache and "1" in inst._group_name_cache
    assert all(inst._group_name_cache[gid] == item for gid, item in original.items())


async def test_config_hook_sync_optional_config_and_unrelated_settings_keep_cache():
    _, inst, _, ws = make_plugin(success())
    assert not inspect.iscoroutinefunction(inst.on_config_update)
    await inst._group_name("bot", 123)
    generation = inst._group_name_generation
    inst.on_config_update({"enable_platform": True, "enable_holiday": False})
    assert "123" in inst._group_name_cache
    assert inst._group_name_generation == generation
    inst.on_config_update({"enable_platform": False})
    assert not inst._group_name_cache
    assert inst._group_name_last_prune is None
    assert inst._group_name_generation > generation
    assert await inst._group_name("bot", 123) is None
    assert await inst._platform_info("bot", private_event()) == ""
    assert len(ws.calls) == 1
    inst.plugin_config = {"enable_platform": True}
    inst.on_config_update()
    assert await inst._group_name("bot", 123) == "测试群"
    assert len(ws.calls) == 2


async def test_direct_config_changes_clear_on_private_and_group_access():
    _, inst, _, ws = make_plugin(success())
    await inst._group_name("bot", 123)
    inst.plugin_config["enable_platform"] = False
    assert await inst._platform_info("bot", private_event()) == ""
    assert not inst._group_name_cache
    assert inst._group_name_last_prune is None
    inst.plugin_config = {"enable_platform": True}
    assert await inst._group_name("bot", 123) == "测试群"
    assert len(ws.calls) == 2
    inst.plugin_config = {"enable_platform": False}
    assert await inst._group_name("bot", 123) is None
    assert not inst._group_name_cache
    assert len(ws.calls) == 2


async def test_instances_and_classmethod_injection_do_not_share_cache_metadata():
    mod, first, clock, _ = make_plugin()
    second = mod.Plugin()
    ws = FakeWS(success("共享连接"))
    assert isinstance(mod.Plugin.__dict__["inject_ws_server"], classmethod)
    mod.Plugin.inject_ws_server(ws)
    del first._ws_server
    assert await first._group_name("bot", 123) == "共享连接"
    assert not second._group_name_cache
    assert second._group_name_last_prune is None
    assert await second._group_name("bot", 123) == "共享连接"
    assert len(ws.calls) == 2
    clock.now = 60.0
    await first._group_name("bot", 123)
    assert first._group_name_last_prune == 60.0
    assert second._group_name_last_prune == 0.0
    await first.on_shutdown()
    assert not first._group_name_cache
    assert "123" in second._group_name_cache


async def test_shutdown_retires_old_instance_and_reload_starts_empty():
    mod, old, _, ws = make_plugin(success())
    mod.Plugin.inject_ws_server(ws)
    await old._group_name("bot", 123)
    generation = old._group_name_generation
    await old.on_shutdown()
    assert not old._group_name_cache
    assert old._group_name_last_prune is None
    assert old._group_name_retired is True
    assert old._group_name_generation > generation
    old.on_config_update({"enable_platform": True})
    assert await old._group_name("bot", 123) is None
    assert await old._platform_info("bot", private_event()) == ""
    assert len(ws.calls) == 1
    replacement = mod.Plugin()
    assert not replacement._group_name_cache
    assert replacement._group_name_last_prune is None
    assert await replacement._group_name("bot", 123) == "测试群"
    assert len(ws.calls) == 2
    await old.on_shutdown()
    assert "123" in replacement._group_name_cache


async def test_inflight_response_cannot_refill_after_disable_and_reenable():
    for response in (success("旧群名"), None, RuntimeError("stale fake failure")):
        _, inst, _, _ = make_plugin()
        held = HeldWS(response)
        inst._ws_server = held
        task = asyncio.create_task(inst._group_name("bot", 123))
        try:
            await asyncio.wait_for(held.started.wait(), timeout=2.0)
            generation = inst._group_name_generation
            inst.on_config_update({"enable_platform": False})
            inst.on_config_update({"enable_platform": True})
            assert inst._group_name_generation > generation
            held.release.set()
            await task
            assert not inst._group_name_cache
            assert inst._group_name_last_prune is None
            current = FakeWS(success("新群名"))
            inst._ws_server = current
            assert await inst._group_name("bot", 123) == "新群名"
            assert inst._group_name_cache["123"][0] == "新群名"
            assert len(current.calls) == 1
        finally:
            held.release.set()
            await asyncio.gather(task, return_exceptions=True)


async def test_inflight_response_cannot_refill_after_shutdown_or_reload():
    for response in (success("旧群名"), None, RuntimeError("retired fake failure")):
        mod, old, _, _ = make_plugin()
        held = HeldWS(response)
        old._ws_server = held
        task = asyncio.create_task(old._group_name("bot", 123))
        try:
            await asyncio.wait_for(held.started.wait(), timeout=2.0)
            await old.on_shutdown()
            replacement = mod.Plugin()
            replacement._ws_server = FakeWS(success("新群名"))
            assert await replacement._group_name("bot", 123) == "新群名"
            held.release.set()
            await task
            assert not old._group_name_cache
            assert old._group_name_last_prune is None
            assert old._group_name_retired is True
            assert replacement._group_name_cache["123"][0] == "新群名"
        finally:
            held.release.set()
            await asyncio.gather(task, return_exceptions=True)


async def test_inflight_response_cannot_refill_after_same_instance_restart():
    for response in (success("旧群名"), None, RuntimeError("stale restart failure")):
        for refill_first in (False, True):
            _, inst, _, _ = make_plugin(success("关闭前缓存"))
            await inst._group_name("bot", "cached")
            held = HeldWS(response)
            inst._ws_server = held
            task = asyncio.create_task(inst._group_name("bot", 123))
            try:
                await asyncio.wait_for(held.started.wait(), timeout=2.0)
                generation = inst._group_name_generation
                await inst.on_shutdown()
                retired_generation = inst._group_name_generation
                assert retired_generation > generation
                await inst.on_startup()
                assert inst._group_name_retired is False
                assert inst._group_name_generation > retired_generation
                assert not inst._group_name_cache
                assert inst._group_name_last_prune is None
                current = FakeWS(success("恢复后群名"))
                inst._ws_server = current
                if refill_first:
                    assert await inst._group_name("bot", 123) == "恢复后群名"
                    fresh_cache = dict(inst._group_name_cache)
                held.release.set()
                await asyncio.wait_for(task, timeout=2.0)
                if refill_first:
                    assert dict(inst._group_name_cache) == fresh_cache
                else:
                    assert not inst._group_name_cache
                    assert inst._group_name_last_prune is None
                assert await inst._group_name("bot", 123) == "恢复后群名"
                assert inst._group_name_cache["123"][0] == "恢复后群名"
                assert len(current.calls) == 1
            finally:
                held.release.set()
                await asyncio.gather(task, return_exceptions=True)


async def check_failed_reload_restores_same_perception(candidate_source):
    from mohobot.interceptors.plugin_system import PluginSystem
    from mohobot.models.onebot import Event

    source = (Path(__file__).resolve().parents[1] / "plugins/perception/main.py").read_text(
        encoding="utf-8",
    )
    # Keep calendar libraries outside this platform lifecycle regression.
    source += "\n_load_calendar_deps = lambda: None\n"
    with tempfile.TemporaryDirectory(prefix="perception_rollback_") as directory:
        root = Path(directory)
        entry = root / "plugins" / "perception" / "main.py"
        entry.parent.mkdir(parents=True)
        entry.write_text(source, encoding="utf-8")
        system = PluginSystem(str(root / "plugins"), str(root / "data"))
        ws = FakeWS(success("回滚前群名"))
        system.set_runtime_refs(ws_server=ws)
        raw = {
            "time": 0, "self_id": 1000, "post_type": "message", "message_type": "group",
            "message_id": 1, "user_id": 2001, "sender": {"user_id": 2001}, "group_id": 123,
            "message": [{"type": kind, "data": {}} for kind in ("image", "record", "video")],
        }
        group = Event.from_dict(raw)
        try:
            assert await system.load_plugins() == 1
            old = system._plugins[0]["instance"]
            old.on_config_update({
                "enable_platform": True, "enable_holiday": False,
                "enable_lunar": False, "enable_solar_term": False,
            })
            before = await system.collect_perception("bot", group, raw)
            for text in ("平台: QQ", "群聊", "群名: 回滚前群名", "含图片", "含语音", "含视频"):
                assert text in before
            assert len(ws.calls) == 1
            assert old._group_name_cache["123"][0] == "回滚前群名"
            generation = old._group_name_generation
            entry.write_text(candidate_source, encoding="utf-8")
            assert await system.reload_plugin("perception") is False
            meta = system._plugins[0]
            assert meta["instance"] is old
            assert meta["loaded"] is True and meta["_ready"] is True
            assert not old._group_name_cache
            assert old._group_name_last_prune is None
            assert old._group_name_generation > generation
            ws.response = success("回滚后新群名")
            after = await system.collect_perception("bot", group, raw)
            for text in ("平台: QQ", "群聊", "群名: 回滚后新群名", "含图片", "含语音", "含视频"):
                assert text in after
            assert "回滚前群名" not in after
            assert len(ws.calls) == 2
            assert old._group_name_retired is False
            assert old._group_name_cache["123"][0] == "回滚后新群名"
            private = private_event()
            private.message = raw["message"]
            private_text = await system.collect_perception("bot", private, {})
            for text in ("平台: QQ", "私聊", "含图片", "含语音", "含视频"):
                assert text in private_text
            assert len(ws.calls) == 2
        finally:
            await system.shutdown_plugins()


async def test_syntax_error_reload_restores_same_perception_instance():
    await check_failed_reload_restores_same_perception("this is not python !!!\n")


async def test_startup_failure_reload_restores_same_perception_instance():
    await check_failed_reload_restores_same_perception(
        "class Plugin:\n"
        "    async def on_startup(self):\n"
        "        raise RuntimeError('candidate startup failure')\n",
    )


async def test_inflight_direct_disable_observed_before_response():
    _, inst, _, _ = make_plugin()
    held = HeldWS(success())
    inst._ws_server = held
    task = asyncio.create_task(inst._group_name("bot", 123))
    try:
        await asyncio.wait_for(held.started.wait(), timeout=2.0)
        inst.plugin_config["enable_platform"] = False
        held.release.set()
        await task
        assert not inst._group_name_cache
        assert inst._group_name_last_prune is None
    finally:
        held.release.set()
        await asyncio.gather(task, return_exceptions=True)


async def _main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            await fn()
            print(f"PASS {name}")


if __name__ == "__main__":
    asyncio.run(_main())
