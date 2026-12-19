"""Issue #137: 增量持久化、导入事务、版本竞争与取消/关闭的离线回归。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "plugins" / "proactive_chat"))
sys.path.insert(0, str(_ROOT / "tests"))

from proactive_chat_core.state_store import ProactiveStateStore
from mohobot.utils.llm_diagnostic import LLMDiagnostic
from test_proactive_chat import _BASE_CONFIG, _Clock, _make_engine


def _seed(key, **values):
    def update(state):
        state["sessions"][key] = dict(values)
    return update


async def test_legacy_import_is_once_read_only_and_preserves_fields():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "state.json"
        legacy = {"version": 1, "sessions": {
            "a:123": {"next_trigger_time": 100, "custom": {"保持": [1, 2]}},
            "b:123": {"auto_trigger_at": 200, "unanswered_count": 3},
        }}
        path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        original, modified = path.read_bytes(), path.stat().st_mtime_ns
        store = ProactiveStateStore(path)
        first = await store.get("a:123")
        assert first["custom"] == {"保持": [1, 2]}
        assert (await store.get("b:123"))["unanswered_count"] == 3
        await store.mutate("a:123", lambda state: state["sessions"].pop("a:123"))
        await store.close()
        assert path.read_bytes() == original and path.stat().st_mtime_ns == modified
        # 原文件留下旧行也不能在重启后复活；有初始化标志后不再解析旧文件。
        path.write_text("now deliberately invalid JSON", encoding="utf-8")
        restarted = ProactiveStateStore(path)
        assert await restarted.get("a:123") is None
        assert (await restarted.get("b:123"))["unanswered_count"] == 3
        await restarted.close()


async def test_bad_legacy_has_no_import_marker_and_can_be_repaired():
    for invalid in ('{"broken":', '{"version":2}', '{"sessions":[]}',
                    '{"sessions":{"invalid-key":{}}}'):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(invalid, encoding="utf-8")
            store = ProactiveStateStore(path)
            try:
                await store.read_all()
            except ValueError:
                pass
            else:
                raise AssertionError("无效旧状态不得静默当成空状态")
            assert path.read_text(encoding="utf-8") == invalid
            with closing(sqlite3.connect(store.path)) as conn:
                assert not conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            path.write_text('{"version":1,"sessions":{"a:u":{"value":1}}}', encoding="utf-8")
            assert (await store.get("a:u"))["value"] == 1
            await store.close()


async def test_import_failure_rolls_back_rows_and_marker_together():
    class FailingStore(ProactiveStateStore):
        calls = 0

        def _save(self, conn, key, entry):
            result = super()._save(conn, key, entry)
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("injected import interruption")
            return result

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "state.json"
        path.write_text('{"sessions":{"a:1":{"v":1},"a:2":{"v":2}}}', encoding="utf-8")
        original = path.read_bytes()
        store = FailingStore(path)
        try:
            await store.read_all()
        except RuntimeError as exc:
            assert str(exc) == "injected import interruption"
        else:
            raise AssertionError("预期导入失败")
        with closing(sqlite3.connect(store.path)) as conn:
            assert not conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        assert path.read_bytes() == original
        restored = await store.read_all()
        assert set(restored) == {"a:1", "a:2"}
        assert restored["a:1"]["v"] == 1
        await store.close()


async def test_row_transaction_rollback_and_monotonic_delete_recreate_revision():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        first = await store.mutate("a:u", _seed("a:u", count=0))

        def fail(state):
            state["sessions"]["a:u"]["count"] = 999
            raise RuntimeError("injected update interruption")

        try:
            await store.mutate("a:u", fail)
        except RuntimeError:
            pass
        else:
            raise AssertionError("事务异常应传播")
        assert await store.get("a:u") == first
        await store.mutate("a:u", lambda state: state["sessions"].pop("a:u"))
        recreated = await store.mutate("a:u", _seed("a:u", count=0))
        assert recreated["_revision"] > first["_revision"]
        assert await store.mutate("a:u", _seed("a:u", count=100),
                                  expected_revision=first["_revision"]) is None
        assert await store.get("a:u") == recreated
        await store.close()


async def test_concurrent_updates_are_atomic_and_bot_isolated():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")

        def increment(state):
            entry = state["sessions"].setdefault("a:u", {"count": 0})
            entry["count"] += 1

        await asyncio.gather(*(store.mutate("a:u", increment) for _ in range(64)))
        await store.mutate("b:u", _seed("b:u", count=7))
        assert (await store.get("a:u"))["count"] == 64
        assert (await store.get("b:u"))["count"] == 7
        await store.close()


async def test_due_queries_have_indexes():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        await store.get("a:u")
        await store.close()
        with closing(sqlite3.connect(store.path)) as conn:
            for field in ("next_trigger_time", "auto_trigger_at"):
                plan = conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT bot_id,user_id FROM sessions "
                    f"WHERE {field} IS NOT NULL AND {field}<=?", (100,),
                ).fetchall()
                assert any(f"sessions_{'next_trigger' if field == 'next_trigger_time' else 'auto_trigger'}"
                           in str(row) for row in plan), plan


async def test_due_order_filters_future_and_bulk_nested_change_persists():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        def seed(state):
            state["sessions"] = {
                "a:2": {"next_trigger_time": 50, "nested": {"v": 1}},
                "a:1": {"next_trigger_time": 50, "auto_trigger_at": 50},
                "b:1": {"next_trigger_time": 200, "auto_trigger_at": 40},
            }
        await store.mutate_all(seed)
        assert await store.due(100) == (["a:1", "a:2"], ["a:1", "b:1"])
        await store.mutate_all(lambda state: state["sessions"]["a:2"]["nested"].update(v=2))
        assert (await store.get("a:2"))["nested"] == {"v": 2}
        await store.close()


async def test_cancelled_caller_keeps_worker_tracked_and_close_drains():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        entered, release = threading.Event(), threading.Event()
        def held(state):
            entered.set()
            assert release.wait(5)
            state["sessions"]["a:u"] = {"saved": True}
        caller = asyncio.create_task(store.mutate("a:u", held))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            caller.cancel()
            try:
                await caller
            except asyncio.CancelledError:
                pass
            closer = asyncio.create_task(store.close())
            await asyncio.sleep(0)
            assert not closer.done() and store._pending
            release.set()
            await closer
            assert not store._pending and store._closed
            restarted = ProactiveStateStore(store.legacy_path)
            assert (await restarted.get("a:u"))["saved"] is True
            await restarted.close()
        finally:
            release.set()
            await store.close()


async def test_repeated_close_cancellation_still_waits_for_worker():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        entered, release = threading.Event(), threading.Event()
        def held(state):
            entered.set()
            assert release.wait(5)
            state["sessions"]["a:u"] = {"saved": True}
        caller = asyncio.create_task(store.mutate("a:u", held))
        closer = second = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            closer = asyncio.create_task(store.close())
            await asyncio.sleep(0)
            closer.cancel()
            await asyncio.sleep(0)
            closer.cancel()
            second = asyncio.create_task(store.close())
            await asyncio.sleep(0)
            assert not closer.done() and not second.done()
            assert store._pending and not store._closed
            release.set()
            await caller
            await second
            try:
                await closer
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("排空后应恢复调用方取消")
            assert store._closed and not store._pending
            try:
                await store.get("a:u")
            except RuntimeError:
                pass
            else:
                raise AssertionError("关闭后不能接收新工作")
        finally:
            release.set()
            await store.close()
            await asyncio.gather(*(task for task in (caller, closer, second) if task),
                                 return_exceptions=True)


async def test_hot_engine_paths_never_load_all_or_write_legacy_json():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "state.json"
        path.write_text('{"version":1,"sessions":{}}', encoding="utf-8")
        original = path.read_bytes(), path.stat().st_mtime_ns
        clock = _Clock()
        engine, llm, mh, _ = _make_engine(_BASE_CONFIG, path, clock)
        await engine.on_startup()
        async def forbidden(*args, **kwargs):
            raise AssertionError("热路径不得读取/改写全量状态")
        engine._read_sessions = forbidden
        engine._mutate_state = forbidden
        await engine.on_private_message("bot_001", 123, "小明")
        clock.now += 61
        await engine.tick()
        assert len(llm.calls) == 1 and len(mh.sent) == 1
        assert (await engine._read_session("bot_001:123"))["unanswered_count"] == 1
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original
        await engine.close()


async def _due_engine(path, reply="在吗？"):
    clock = _Clock()
    engine, llm, mh, ctx = _make_engine(_BASE_CONFIG, path, clock)
    llm.reply = reply
    await engine._mutate_state(_seed(
        "bot_001:123", last_message_time=clock.now, unanswered_count=0,
        next_trigger_time=clock.now, last_scheduled_at=clock.now - 60,
    ))
    return engine, clock, llm, mh, ctx


async def test_equal_timestamp_new_message_wins_every_generation_outcome():
    for reply in ("有效正文", "", "[SKIP]", "[PAUSE]", "[SCHEDULE: 1970-01-01 09:00]"):
        with tempfile.TemporaryDirectory() as td:
            engine, clock, llm, mh, _ = await _due_engine(Path(td) / "state.json", reply)
            captured = []
            async def arrive():
                await engine.on_private_message("bot_001", 123, "新来信")
                captured.append(await engine._read_session("bot_001:123"))
            llm.on_call = arrive
            await engine.tick()
            assert mh.sent == []
            assert await engine._read_session("bot_001:123") == captured[0], reply
            assert captured[0]["last_message_time"] == clock.now
            await engine.close()


async def test_delete_recreate_during_generation_cannot_be_sent_or_overwritten():
    with tempfile.TemporaryDirectory() as td:
        engine, _, llm, mh, _ = await _due_engine(Path(td) / "state.json")
        snapshots = []
        async def replace():
            await engine._mutate_session("bot_001:123", lambda state: state["sessions"].pop("bot_001:123"))
            await engine.on_private_message("bot_001", 123, "重建")
            snapshots.append(await engine._read_session("bot_001:123"))
        llm.on_call = replace
        await engine.tick()
        assert mh.sent == []
        assert await engine._read_session("bot_001:123") == snapshots[0]
        await engine.close()


async def test_config_disable_reenable_invalidates_old_generation():
    with tempfile.TemporaryDirectory() as td:
        engine, _, llm, mh, _ = await _due_engine(Path(td) / "state.json")
        async def change():
            engine.update_config({"enable": False})
            engine.update_config({"enable": True})
        llm.on_call = change
        await engine.tick()
        assert mh.sent == []
        assert "next_trigger_time" not in await engine._read_session("bot_001:123")
        await engine.close()


async def test_message_during_final_ban_check_cancels_old_send():
    with tempfile.TemporaryDirectory() as td:
        engine, _, _, mh, _ = await _due_engine(Path(td) / "state.json")
        class Ban:
            calls = 0
            async def is_banned(self, key, target):
                self.calls += 1
                if self.calls == 2:
                    await engine.on_private_message("bot_001", 123, "检查期间来信")
                return False, ""
        store = Ban()
        original_ref = engine._get_ref
        engine._get_ref = lambda name: store if name == "ban_store" else original_ref(name)
        await engine.tick()
        assert store.calls == 2 and mh.sent == []
        assert (await engine._read_session("bot_001:123"))["sender_name"] == "检查期间来信"
        await engine.close()


async def test_disable_cleanup_failure_is_retried():
    with tempfile.TemporaryDirectory() as td:
        engine, _, _, _, _ = await _due_engine(Path(td) / "state.json")
        engine.update_config({"enable": False})
        original = engine._store.mutate_all
        calls = []
        async def flaky(fn):
            calls.append(True)
            if len(calls) == 1:
                raise OSError("injected disk failure")
            return await original(fn)
        with patch.object(engine._store, "mutate_all", flaky):
            try:
                await engine.tick()
            except OSError:
                pass
            else:
                raise AssertionError("落盘失败应报告")
            assert engine._pending_disable_cleanup
            await engine.tick()
        assert len(calls) == 2 and not engine._pending_disable_cleanup
        assert "next_trigger_time" not in await engine._read_session("bot_001:123")
        await engine.close()


async def test_cancelled_callers_late_io_error_is_logged_once():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        entered, release = threading.Event(), threading.Event()
        failure = OSError("injected detached disk failure")
        def held():
            entered.set()
            assert release.wait(5)
            raise failure
        with patch("proactive_chat_core.state_store.logger") as log:
            caller = asyncio.create_task(store._run(held))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                caller.cancel()
                try:
                    await caller
                except asyncio.CancelledError:
                    pass
                release.set()
                await store.close()
                assert not store._pending and store._closed
                log.opt.assert_called_once_with(exception=failure)
                log.opt.return_value.error.assert_called_once()
            finally:
                release.set()
                await store.close()


async def test_two_store_initializations_and_mutations_share_one_database():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "state.json"
        path.write_text('{"sessions":{"a:u":{"count":0}}}', encoding="utf-8")
        first, second = ProactiveStateStore(path), ProactiveStateStore(path)
        try:
            snapshots = await asyncio.gather(first.get("a:u"), second.get("a:u"))
            assert snapshots[0] == snapshots[1]
            def increment(state):
                state["sessions"]["a:u"]["count"] += 1
            await asyncio.gather(*(store.mutate("a:u", increment)
                                   for store in (first, second) for _ in range(8)))
            assert (await first.get("a:u"))["count"] == 16
        finally:
            await asyncio.gather(first.close(), second.close())


async def test_corrupt_sqlite_does_not_fall_back_to_old_json():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "state.json"
        path.write_text('{"sessions":{"a:u":{"v":1}}}', encoding="utf-8")
        store = ProactiveStateStore(path)
        corrupt = b"not a SQLite database\n"
        store.path.write_bytes(corrupt)
        try:
            await store.get("a:u")
        except sqlite3.DatabaseError:
            pass
        else:
            raise AssertionError("损坏数据库不得被旧 JSON 静默替代")
        assert store.path.read_bytes() == corrupt
        await store.close()


async def test_message_during_send_wins_followup_count_and_schedule():
    with tempfile.TemporaryDirectory() as td:
        engine, _, _, mh, _ = await _due_engine(Path(td) / "state.json")
        snapshots = []
        original = mh.send_proactive_reply
        async def send(bot_id, event, text):
            result = await original(bot_id, event, text)
            await engine.on_private_message("bot_001", 123, "发送期间回复")
            snapshots.append(await engine._read_session("bot_001:123"))
            return result
        mh.send_proactive_reply = send
        await engine.tick()
        assert len(mh.sent) == 1
        assert await engine._read_session("bot_001:123") == snapshots[0]
        assert snapshots[0]["unanswered_count"] == 0
        await engine.close()


async def test_disable_cleanup_queued_before_reenable_cannot_clear_new_schedule():
    with tempfile.TemporaryDirectory() as td:
        engine, _, _, _, _ = await _due_engine(Path(td) / "state.json")
        engine.update_config({"enable": False})
        original = engine._store.mutate_all
        queued, release = asyncio.Event(), asyncio.Event()
        async def held(fn):
            queued.set()
            await release.wait()
            return await original(fn)
        with patch.object(engine._store, "mutate_all", held):
            cleanup = asyncio.create_task(engine.tick())
            await queued.wait()
            engine.update_config({"enable": True})
            await engine.on_private_message("bot_001", 123, "重新开启后来信")
            snapshot = await engine._read_session("bot_001:123")
            release.set()
            await cleanup
        assert await engine._read_session("bot_001:123") == snapshot
        await engine.close()


async def test_generation_exception_cannot_reschedule_over_equal_timestamp_message():
    with tempfile.TemporaryDirectory() as td:
        engine, _, llm, mh, _ = await _due_engine(Path(td) / "state.json")
        snapshots = []
        async def arrive_then_fail():
            await engine.on_private_message("bot_001", 123, "异常期间来信")
            snapshots.append(await engine._read_session("bot_001:123"))
            raise RuntimeError("injected generation failure")
        llm.on_call = arrive_then_fail
        await engine.tick()
        assert mh.sent == []
        assert await engine._read_session("bot_001:123") == snapshots[0]
        await engine.close()


async def test_benign_config_update_rearms_owned_claim_for_all_llm_outcomes():
    for reply in ("正文", "", None, "[SKIP]", "[PAUSE]", "[SCHEDULE: 1970-01-01 09:00]"):
        with tempfile.TemporaryDirectory() as td:
            engine, clock, llm, mh, _ = await _due_engine(Path(td) / "state.json", reply)
            async def change():
                engine.update_config({"proactive_prompt": "新提示词", "min_interval_minutes": 2,
                                      "max_interval_minutes": 2})
            llm.on_call = change
            try:
                await engine.tick()
                entry = await engine._read_session("bot_001:123")
                assert mh.sent == []
                assert entry["unanswered_count"] == 0
                assert entry["next_trigger_time"] == clock.now + 120, reply
                llm.on_call = None
                llm.reply = "新一轮正文"
                clock.now = entry["next_trigger_time"]
                await engine.tick()
                assert len(mh.sent) == 1 and len(llm.calls) == 2
            finally:
                await engine.close()


async def test_config_change_during_send_preserves_count_and_current_window():
    with tempfile.TemporaryDirectory() as td:
        engine, clock, _, mh, _ = await _due_engine(Path(td) / "state.json")
        original = mh.send_proactive_reply
        async def send(bot_id, event, text):
            result = await original(bot_id, event, text)
            engine.update_config({"min_interval_minutes": 2, "max_interval_minutes": 2})
            return result
        mh.send_proactive_reply = send
        try:
            await engine.tick()
            entry = await engine._read_session("bot_001:123")
            assert len(mh.sent) == 1 and entry["unanswered_count"] == 1
            assert entry["next_trigger_time"] == clock.now + 120
        finally:
            await engine.close()


async def test_config_change_during_send_respects_new_cap_and_disable():
    for change in ({"max_unanswered_times": 1}, {"enable": False}):
        with tempfile.TemporaryDirectory() as td:
            engine, _, _, mh, _ = await _due_engine(Path(td) / "state.json")
            original = mh.send_proactive_reply
            async def send(bot_id, event, text):
                result = await original(bot_id, event, text)
                engine.update_config(change)
                return result
            mh.send_proactive_reply = send
            try:
                await engine.tick()
                entry = await engine._read_session("bot_001:123")
                assert len(mh.sent) == 1 and entry["unanswered_count"] == 1
                assert "next_trigger_time" not in entry
            finally:
                await engine.close()


async def test_explicit_schedule_during_send_stays_cleared_after_disable():
    # Cover both an outstanding cleanup and the disable/re-enable race. Cleanup
    # runs after the trigger was claimed (so it leaves the row revision intact);
    # final bookkeeping must still notice the invalidated generation.
    for cleanup, reenable in ((False, False), (True, False), (True, True)):
        with tempfile.TemporaryDirectory() as td:
            engine, _, _, mh, _ = await _due_engine(
                Path(td) / "state.json", "已发送正文 [SCHEDULE: 1970-01-01 09:00]",
            )
            original = mh.send_proactive_reply
            sending, release = asyncio.Event(), asyncio.Event()

            async def send(bot_id, event, text):
                sending.set()
                await release.wait()
                return await original(bot_id, event, text)

            mh.send_proactive_reply = send
            task = asyncio.create_task(engine.tick())
            try:
                await asyncio.wait_for(sending.wait(), 5)
                engine.update_config({"enable": False})
                if cleanup:
                    await engine.tick()
                    assert "next_trigger_time" not in await engine._read_session("bot_001:123")
                if reenable:
                    engine.update_config({"enable": True})
                release.set()
                await task

                entry = await engine._read_session("bot_001:123")
                assert mh.sent == [{"bot_id": "bot_001", "text": "已发送正文"}]
                assert entry["unanswered_count"] == 1
                assert "next_trigger_time" not in entry, (cleanup, reenable, entry)
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await engine.close()


async def test_config_recovery_never_overwrites_new_message_or_deleted_row():
    for remove in (False, True):
        with tempfile.TemporaryDirectory() as td:
            engine, _, llm, mh, _ = await _due_engine(Path(td) / "state.json")
            snapshots = []
            async def change():
                engine.update_config({"proactive_prompt": "新提示词"})
                if remove:
                    await engine._mutate_session("bot_001:123", lambda st: st["sessions"].pop("bot_001:123"))
                else:
                    await engine.on_private_message("bot_001", "123", "新来信")
                snapshots.append(await engine._read_session("bot_001:123"))
            llm.on_call = change
            try:
                await engine.tick()
                assert mh.sent == []
                assert await engine._read_session("bot_001:123") == snapshots[0]
            finally:
                await engine.close()


async def test_stale_exclusion_deletion_rechecks_config_before_transaction():
    with tempfile.TemporaryDirectory() as td:
        engine, _, _, _, _ = await _due_engine(Path(td) / "state.json")
        before = await engine._read_session("bot_001:123")
        engine.update_config({"exclude_users": ["123"]})
        original = engine._store._operation
        entered, release = threading.Event(), threading.Event()
        def held(fn, write=False):
            entered.set()
            assert release.wait(5)
            return original(fn, write)
        engine._store._operation = held
        old = asyncio.create_task(engine.on_private_message("bot_001", "123", "旧排除消息"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            engine._store._operation = original
            engine.update_config({"exclude_users": []})
            release.set()
            await old
            assert await engine._read_session("bot_001:123") == before
        finally:
            release.set()
            await asyncio.gather(old, return_exceptions=True)
            await engine.close()


async def test_observation_workers_preserve_arrival_order_with_equal_timestamps():
    for newer_time in (1000, 1050):
        with tempfile.TemporaryDirectory() as td:
            clock = _Clock()
            engine, _, _, _ = _make_engine(_BASE_CONFIG, Path(td) / "state.json", clock)
            await engine.on_startup()
            original = engine._store._operation
            entered, release = threading.Event(), threading.Event()
            def held(fn, write=False):
                entered.set()
                assert release.wait(5)
                return original(fn, write)
            engine._store._operation = held
            old = asyncio.create_task(engine.on_private_message("bot_001", "123", "older"))
            newer = None
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                engine._store._operation = original
                clock.now = newer_time
                newer = asyncio.create_task(engine.on_private_message("bot_001", "123", "newer"))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                release.set()
                await asyncio.gather(old, newer)
                entry = await engine._read_session("bot_001:123")
                assert entry["sender_name"] == "newer"
                assert entry["last_message_time"] == newer_time
                assert entry["next_trigger_time"] == newer_time + 60
            finally:
                release.set()
                await asyncio.gather(*(task for task in (old, newer) if task), return_exceptions=True)
                await engine.close()


async def test_cancelled_mutation_keeps_session_order_until_worker_completes():
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        await store.get("a:u")
        original = store._operation
        entered, release = threading.Event(), threading.Event()
        def held(fn, write=False):
            entered.set()
            assert release.wait(5)
            return original(fn, write)
        store._operation = held
        old = asyncio.create_task(store.mutate("a:u", _seed("a:u", value="older")))
        newer = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
            store._operation = original
            newer = asyncio.create_task(store.mutate("a:u", _seed("a:u", value="newer")))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            release.set()
            await newer
            await store.close()
            restarted = ProactiveStateStore(store.legacy_path)
            try:
                assert (await restarted.get("a:u"))["value"] == "newer"
            finally:
                await restarted.close()
        finally:
            release.set()
            await asyncio.gather(*(task for task in (old, newer) if task), return_exceptions=True)
            await store.close()


async def test_session_order_locks_do_not_retain_historical_keys():
    import gc
    with tempfile.TemporaryDirectory() as td:
        store = ProactiveStateStore(Path(td) / "state.json")
        try:
            for number in range(100):
                key = f"bot:{number}"
                await store.mutate(key, _seed(key, value=number))
            await asyncio.sleep(0)
            gc.collect()
            assert len(store._key_locks) == 0
        finally:
            await store.close()


async def test_framework_startup_retry_replaces_closed_engine_after_legacy_repair():
    import shutil
    from mohobot.interceptors.plugin_system import PluginSystem
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        target = root / "plugins" / "proactive_chat"
        target.parent.mkdir()
        shutil.copytree(_ROOT / "plugins" / "proactive_chat", target,
                        ignore=shutil.ignore_patterns("__pycache__"))
        path = root / "data" / "proactive_chat" / "state.json"
        path.parent.mkdir(parents=True)
        path.write_text("{invalid", encoding="utf-8")
        ps = PluginSystem(plugins_dir=str(target.parent), data_dir=str(root / "data"))
        try:
            assert await ps.load_plugins() == 0
            meta = ps._plugins[0]
            instance = meta["instance"]
            old = instance.engine
            assert not meta["_ready"] and "Expecting property name" in meta["error"]
            await instance.on_shutdown()
            await instance.on_tick()
            assert instance.engine is old and old._closed and not old._store._pending
            path.write_text('{"version":1,"sessions":{}}', encoding="utf-8")
            await ps.startup_plugins()
            assert meta["_ready"] and meta["loaded"], meta["error"]
            assert instance.engine is not old and old._store._closed
            await instance.engine.on_private_message("bot_001", "123", "重试成功")
            assert (await instance.engine._read_session("bot_001:123"))["sender_name"] == "重试成功"
        finally:
            await ps.shutdown_plugins()


async def test_ownership_read_waits_for_prior_write_without_blocking_other_sessions():
    for cancel_writer in (False, True):
        with tempfile.TemporaryDirectory() as td:
            store = ProactiveStateStore(Path(td) / "state.json")
            await store.mutate("a:u", _seed("a:u", value="old"))
            await store.mutate("b:u", _seed("b:u", value="independent"))
            entered, release = threading.Event(), threading.Event()
            original = store._save
            def held(conn, key, entry):
                result = original(conn, key, entry)
                if key == "a:u":
                    entered.set()
                    assert release.wait(5), "测试必须释放真实提交屏障"
                return result
            writer = reader = None
            try:
                with patch.object(store, "_save", held):
                    writer = asyncio.create_task(store.mutate("a:u", _seed("a:u", value="new")))
                    assert await asyncio.to_thread(entered.wait, 5)
                    if cancel_writer:
                        writer.cancel()
                        await asyncio.gather(writer, return_exceptions=True)
                    reader = asyncio.create_task(store.get("a:u"))
                    other = await asyncio.wait_for(store.get("b:u"), 2)
                    assert other["value"] == "independent", "不可串行化所有会话读取"
                    try:
                        snapshot = await asyncio.wait_for(asyncio.shield(reader), 0.05)
                    except asyncio.TimeoutError:
                        snapshot = None
                    release.set()
                    if not cancel_writer:
                        await writer
                    assert (await reader)["value"] == "new", snapshot
            finally:
                release.set()
                await asyncio.gather(*(task for task in (writer, reader) if task),
                                     return_exceptions=True)
                await store.close()


async def test_uncommitted_incoming_message_blocks_old_proactive_send():
    for phase in ("generation", "final_ban_check"):
        with tempfile.TemporaryDirectory() as td:
            engine, clock, llm, mh, _ = await _due_engine(Path(td) / "state.json")
            entered, release = threading.Event(), threading.Event()
            read_queued = asyncio.Event()
            original_save, original_get = engine._store._save, engine._store.get
            incoming = tick = None
            def held(conn, key, entry):
                result = original_save(conn, key, entry)
                if entry.get("sender_name") == "incoming-before-commit":
                    entered.set()
                    assert release.wait(5), "测试必须释放真实提交屏障"
                return result
            async def get(key):
                if entered.is_set() and not release.is_set():
                    read_queued.set()
                return await original_get(key)
            async def arrive():
                nonlocal incoming
                clock.now += 1
                incoming = asyncio.create_task(engine.on_private_message(
                    "bot_001", "123", "incoming-before-commit",
                ))
                assert await asyncio.to_thread(entered.wait, 5)
            if phase == "generation":
                llm.on_call = arrive
            else:
                class Ban:
                    calls = 0
                    async def is_banned(self, key, target):
                        self.calls += 1
                        if self.calls == 2:
                            await arrive()
                        return False, ""
                ban = Ban()
                original_ref = engine._get_ref
                engine._get_ref = lambda name: ban if name == "ban_store" else original_ref(name)
            try:
                with patch.object(engine._store, "_save", held), patch.object(engine._store, "get", get):
                    tick = asyncio.create_task(engine.tick())
                    await asyncio.wait_for(read_queued.wait(), 5)
                    try:
                        await asyncio.wait_for(asyncio.shield(tick), 0.05)
                    except asyncio.TimeoutError:
                        pass
                    release.set()
                    await asyncio.gather(tick, incoming)
                assert mh.sent == [], phase
                latest = await engine._read_session("bot_001:123")
                assert latest["sender_name"] == "incoming-before-commit"
                assert latest["unanswered_count"] == 0
                assert latest["next_trigger_time"] == clock.now + 60
            finally:
                release.set()
                await asyncio.gather(*(task for task in (tick, incoming) if task), return_exceptions=True)
                await engine.close()


async def test_unrelated_exclusion_change_rearms_all_generation_outcomes():
    for reply in ("正文", "", None, "[SKIP]", "[PAUSE]", "[SCHEDULE: 1970-01-01 09:00]",
                  "正文[SCHEDULE: 1970-01-01 09:00]", LLMDiagnostic("[调用失败]")):
        with tempfile.TemporaryDirectory() as td:
            engine, clock, llm, mh, _ = await _due_engine(Path(td) / "state.json", reply)
            async def change_other_user():
                engine.update_config({"exclude_users": ["999"]})
            llm.on_call = change_other_user
            try:
                await engine.tick()
                entry = await engine._read_session("bot_001:123")
                assert engine._tracks_user("123") and mh.sent == []
                assert entry["next_trigger_time"] == clock.now + 60, reply
                llm.on_call = None
                llm.reply = "按新配置继续"
                clock.now = entry["next_trigger_time"]
                await engine.tick()
                assert len(llm.calls) == 2 and len(mh.sent) == 1
            finally:
                await engine.close()


async def test_queued_observation_rechecks_target_eligibility_only():
    for change, allowed in (({"exclude_users": ["999"]}, True),
                            ({"exclude_users": ["456"]}, False),
                            ({"enable": False}, False)):
        with tempfile.TemporaryDirectory() as td:
            engine, _, _, _, _ = await _due_engine(Path(td) / "state.json")
            original = engine._store._operation
            entered, release = threading.Event(), threading.Event()
            def held(fn, write=False):
                entered.set()
                assert release.wait(5)
                return original(fn, write)
            observer = None
            try:
                with patch.object(engine._store, "_operation", held):
                    observer = asyncio.create_task(engine.on_private_message("bot_001", "456", "allowed"))
                    assert await asyncio.to_thread(entered.wait, 5)
                    engine.update_config(change)
                    release.set()
                    await observer
                entry = await engine._read_session("bot_001:456")
                assert (entry is not None) is allowed, change
                if allowed:
                    assert entry["sender_name"] == "allowed" and entry["next_trigger_time"] == 1060
            finally:
                release.set()
                if observer:
                    await asyncio.gather(observer, return_exceptions=True)
                await engine.close()


async def test_actual_target_exclusion_prevents_generation_rearm_for_all_outcomes():
    for reply in ("正文", "", None, "[SKIP]", "[PAUSE]", "[SCHEDULE: 1970-01-01 09:00]",
                  "正文[SCHEDULE: 1970-01-01 09:00]", LLMDiagnostic("[调用失败]")):
        with tempfile.TemporaryDirectory() as td:
            engine, _, llm, mh, _ = await _due_engine(Path(td) / "state.json", reply)
            async def exclude_target():
                engine.update_config({"exclude_users": ["123"]})
            llm.on_call = exclude_target
            try:
                await engine.tick()
                entry = await engine._read_session("bot_001:123")
                assert mh.sent == []
                assert "next_trigger_time" not in entry and "auto_trigger_at" not in entry, reply
            finally:
                await engine.close()


async def test_unrelated_exclusion_change_at_final_check_preserves_future_schedule():
    with tempfile.TemporaryDirectory() as td:
        engine, clock, _, mh, _ = await _due_engine(Path(td) / "state.json")
        class Ban:
            calls = 0
            async def is_banned(self, key, target):
                self.calls += 1
                if self.calls == 2:
                    engine.update_config({"exclude_users": ["999"]})
                return False, ""
        ban = Ban()
        original_ref = engine._get_ref
        engine._get_ref = lambda name: ban if name == "ban_store" else original_ref(name)
        try:
            await engine.tick()
            entry = await engine._read_session("bot_001:123")
            assert mh.sent == [] and entry["next_trigger_time"] == clock.now + 60
        finally:
            await engine.close()


if __name__ == "__main__":
    for name, fn in tuple(globals().items()):
        if name.startswith("test_"):
            if asyncio.iscoroutinefunction(fn):
                asyncio.run(fn())
            else:
                fn()
            print(f"PASS {name}")
