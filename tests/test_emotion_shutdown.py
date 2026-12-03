"""Emotion shutdown owns accepted analyses until final persistence completes."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.emotion.manager import EmotionManager
from mohobot.models.config import EmotionConfig
from mohobot.services.task_supervisor import TaskSupervisor


def _manager(path, supervisor=None):
    return EmotionManager(
        data_dir=str(path),
        config=EmotionConfig(
            enabled=True, smart_update=False, max_concurrent=1,
            analysis_round_cooldown=0, min_interval_sec=0,
        ),
        llm_service=None,
        task_supervisor=supervisor,
    )


def _disk_favor(path):
    payload = json.loads((path / "emotion/bot/user_states.json").read_text("utf-8"))
    return payload["user"]["favor"]


async def test_shutdown_drains_running_and_queued_analyses_before_flush():
    for supervisor in (None, TaskSupervisor()):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            manager = _manager(path, supervisor)
            await manager.set_favor("bot", "user", 0)
            await manager.flush()
            entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            calls = []

            async def analyze(*args, **kwargs):
                calls.append(1)
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()  # A provider may need asynchronous cancellation cleanup.
                return {"favor": 3, "source": "test"}

            manager._expert.analyze = analyze
            manager.schedule_turn("bot", SimpleNamespace(user_id="user"), "hello", "reply")
            await asyncio.wait_for(entered.wait(), 1)
            queued = asyncio.create_task(manager.process_turn("bot", "queued", "hello", "reply"))
            await asyncio.sleep(0)
            closing = asyncio.create_task(manager.shutdown())
            try:
                await asyncio.sleep(0.02)
                assert not closing.done(), "shutdown returned while accepted analysis could still mutate"
                await asyncio.wait_for(cancelled.wait(), 1)
                manager.schedule_turn("bot", SimpleNamespace(user_id="late"), "hello", "reply")
                await manager.process_turn("bot", "late-direct", "hello", "reply")
                assert calls == [1]
            finally:
                release.set()
                await closing
                await asyncio.gather(queued, return_exceptions=True)
            assert (await manager.get_state("bot", "user")).favor == _disk_favor(path) == 0
            persisted = json.loads((path / "emotion/bot/user_states.json").read_text("utf-8"))
            assert persisted["user"]["force_update_counter"] == 1
            assert (await manager.get_state("bot", "user")).force_update_counter == 1
            assert manager._store.stats()["dirty_bots"] == 0
            assert manager._pending_analysis == manager._running_analysis == 0
            assert not manager._turn_tasks
            if supervisor is not None:
                assert not await supervisor.shutdown()


async def test_shutdown_caller_cancel_waits_for_final_flush_and_is_retryable():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 4)
        original = manager._store.flush
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def flush():
            calls.append(1)
            entered.set()
            await release.wait()
            await original()

        manager._store.flush = flush
        first = asyncio.create_task(manager.shutdown())
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(manager.shutdown())
        first.cancel()
        await asyncio.sleep(0.01)
        assert not first.done()
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        await manager.shutdown()
        assert calls == [1]
        assert _disk_favor(path) == 4
        assert manager._store.stats()["dirty_bots"] == 0


async def test_shutdown_rejects_command_write_that_was_waiting_for_state():
    with tempfile.TemporaryDirectory() as tmp:
        manager = _manager(tmp)
        await manager.set_favor("bot", "user", 2)
        entered, release = asyncio.Event(), asyncio.Event()
        original = manager.get_state

        async def get_state(*args):
            state = await original(*args)
            entered.set()
            await release.wait()
            return state

        manager.get_state = get_state
        writing = asyncio.create_task(manager.set_favor("bot", "user", 9))
        await asyncio.wait_for(entered.wait(), 1)
        await manager.shutdown()
        release.set()
        result = await asyncio.gather(writing, return_exceptions=True)
        assert isinstance(result[0], RuntimeError)
        assert _disk_favor(Path(tmp)) == 2
        assert (await original("bot", "user")).favor == 2
        assert manager._store.stats()["dirty_bots"] == 0


async def test_shutdown_timeout_keeps_analysis_owned_and_rejects_new_work():
    with tempfile.TemporaryDirectory() as tmp:
        manager = _manager(tmp)
        await manager.set_favor("bot", "user", 0)
        entered, release = asyncio.Event(), asyncio.Event()

        async def analyze(*args, **kwargs):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return {"favor": 3, "source": "test"}

        manager._expert.analyze = analyze
        turn = asyncio.create_task(manager.process_turn("bot", "user", "hello", "reply"))
        await asyncio.wait_for(entered.wait(), 1)
        with patch("mohobot.emotion.manager.SHUTDOWN_TIMEOUT", 0.01):
            try:
                await manager.shutdown()
            except TimeoutError:
                pass
            else:
                raise AssertionError("incomplete shutdown must not report success")
        assert turn in manager._turn_tasks
        assert not manager.enabled
        await manager.process_turn("bot", "late", "hello", "reply")
        release.set()
        await turn
        await manager.shutdown()
        assert not manager._turn_tasks
        assert _disk_favor(Path(tmp)) == 0


async def test_final_flush_failure_is_retryable_and_new_manager_restores_disk():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 6)
        original = manager._store.save

        async def fail(bot_id):
            raise OSError("injected disk failure")

        manager._store.save = fail
        try:
            await manager.shutdown()
        except RuntimeError:
            pass
        else:
            raise AssertionError("dirty data must prevent a successful shutdown")
        assert manager._store.stats()["dirty_bots"] == 1
        manager._store.save = original
        await manager.shutdown()
        try:
            await manager.startup()
        except RuntimeError:
            pass
        else:
            raise AssertionError("retired instance must not admit an old generation")
        restored = _manager(path)
        await restored.startup()
        assert (await restored.get_state("bot", "user")).favor == 6
        await restored.set_favor("bot", "user", 7)
        await restored.shutdown()
        assert _disk_favor(path) == 7


async def test_cancelled_autosave_preserves_dirty_bots_for_final_flush():
    with tempfile.TemporaryDirectory() as tmp:
        manager = _manager(tmp)
        await manager.set_favor("bot", "user", 2)
        await manager.set_favor("second", "user", 5)
        entered = asyncio.Event()
        original = manager._store.save

        async def save(bot_id):
            entered.set()
            await asyncio.Event().wait()

        manager._store.save = save
        manager._save_task = asyncio.create_task(manager._store.flush())
        await asyncio.wait_for(entered.wait(), 1)
        manager._store.save = original
        await manager.shutdown()
        assert _disk_favor(Path(tmp)) == 2
        second = json.loads((Path(tmp) / "emotion/second/user_states.json").read_text("utf-8"))
        assert second["user"]["favor"] == 5
        assert manager._store.stats()["dirty_bots"] == 0
