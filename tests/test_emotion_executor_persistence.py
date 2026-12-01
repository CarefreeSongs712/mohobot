"""Emotion persistence owns executor writes until completion, including cancellation."""

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

import aiofiles.threadpool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.emotion.manager import EmotionManager
from mohobot.models.config import EmotionConfig


def _manager(path):
    return EmotionManager(str(path), EmotionConfig(enabled=True), None)


class _WriteOpenGate:
    """Hold a real write worker before open; cover old aiofiles and atomic writes."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.loop = asyncio.get_running_loop()
        self.claimed = False
        self._lock = threading.Lock()

    def _hold(self, call, *args, **kwargs):
        with self._lock:
            first = not self.claimed
            self.claimed = True
        if first:
            self.loop.call_soon_threadsafe(self.entered.set)
            if not self.release.wait(5):
                raise TimeoutError("test did not release write worker")
        try:
            return call(*args, **kwargs)
        finally:
            if first:
                self.finished.set()

    def __enter__(self):
        sync_open, fdopen = aiofiles.threadpool.sync_open, os.fdopen

        def open_file(file, mode="r", *args, **kwargs):
            if mode == "w" and Path(file).name == "user_states.json":
                return self._hold(sync_open, file, mode, *args, **kwargs)
            return sync_open(file, mode, *args, **kwargs)

        def open_temporary(fd, *args, **kwargs):
            return self._hold(fdopen, fd, *args, **kwargs)

        self._aio_patch = patch("aiofiles.threadpool.sync_open", open_file)
        self._fd_patch = patch("os.fdopen", open_temporary)
        self._fd_patch.start()
        self._aio_patch.start()
        return self

    def __exit__(self, *args):
        self.release.set()
        self._aio_patch.stop()
        self._fd_patch.stop()


async def test_shutdown_retains_autosave_until_executor_open_has_completed():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 1)
        await manager.flush()
        target = path / "emotion/bot/user_states.json"
        before = target.read_bytes()
        await manager.set_favor("bot", "user", 7)
        with _WriteOpenGate() as gate:
            autosave = asyncio.create_task(manager._store.flush())
            manager._save_task = autosave
            await asyncio.wait_for(gate.entered.wait(), 1)
            closed = False
            try:
                with patch("mohobot.emotion.manager.SHUTDOWN_TIMEOUT", 0.03):
                    try:
                        await manager.shutdown()
                    except TimeoutError:
                        pass
                    else:
                        closed = True
                assert not closed, "shutdown reported success before its write worker exited"
                assert manager._save_task is autosave and not autosave.done()
                assert target.read_bytes() == before
                assert not manager.enabled
            finally:
                gate.release.set()
                await asyncio.gather(autosave, return_exceptions=True)
                await manager.shutdown()
                assert await asyncio.to_thread(gate.finished.wait, 1)
            assert json.loads(target.read_text("utf-8"))["user"]["favor"] == 7
            assert manager._store.stats()["dirty_bots"] == 0
            restored = _manager(path)
            assert (await restored.get_state("bot", "user")).favor == 7
            await restored.shutdown()


async def test_repeated_cancellation_does_not_release_flush_before_worker():
    with tempfile.TemporaryDirectory() as tmp:
        manager = _manager(tmp)
        await manager.set_favor("bot", "user", 3)
        with _WriteOpenGate() as gate:
            flushing = asyncio.create_task(manager.flush())
            await asyncio.wait_for(gate.entered.wait(), 1)
            try:
                flushing.cancel()
                await asyncio.sleep(0)
                flushing.cancel()
                await asyncio.sleep(0.01)
                assert not flushing.done(), "cancelled flush detached its executor worker"
            finally:
                gate.release.set()
                results = await asyncio.gather(flushing, return_exceptions=True)
                assert isinstance(results[0], asyncio.CancelledError)
                assert await asyncio.to_thread(gate.finished.wait, 1)
            assert manager._store.stats()["dirty_bots"] == 1
            await manager.shutdown()
            assert manager._store.stats()["dirty_bots"] == 0


async def test_failed_atomic_replace_preserves_old_json_and_dirty_retry():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 1)
        await manager.flush()
        target = path / "emotion/bot/user_states.json"
        before = target.read_bytes()
        await manager.set_favor("bot", "user", 9)
        with patch("os.replace", side_effect=OSError("injected replace failure")):
            try:
                await manager.shutdown()
            except RuntimeError:
                pass
            else:
                raise AssertionError("failed replace must block successful shutdown")
        assert target.read_bytes() == before
        assert manager._store.stats()["dirty_bots"] == 1
        assert not list(target.parent.glob(".emotion-*.tmp"))
        await manager.shutdown()
        assert json.loads(target.read_text("utf-8"))["user"]["favor"] == 9
        assert manager._store.stats()["dirty_bots"] == 0


async def test_concurrent_flush_keeps_latest_state_after_cancelled_writer():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 1)
        await manager.flush()
        await manager.set_favor("bot", "user", 3)
        with _WriteOpenGate() as gate:
            first = asyncio.create_task(manager.flush())
            await asyncio.wait_for(gate.entered.wait(), 1)
            await manager.set_favor("bot", "user", 9)
            second = asyncio.create_task(manager.flush())
            try:
                first.cancel()
                await asyncio.sleep(0.01)
                assert not first.done() and not second.done()
            finally:
                gate.release.set()
                result = await asyncio.gather(first, second, return_exceptions=True)
                assert isinstance(result[0], asyncio.CancelledError)
                assert result[1] is None
            await manager.shutdown()
            target = path / "emotion/bot/user_states.json"
            assert json.loads(target.read_text("utf-8"))["user"]["favor"] == 9
            assert manager._store.stats()["dirty_bots"] == 0


async def test_memory_replace_failure_retains_bot_for_full_retry():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        manager = _manager(path)
        await manager.set_favor("bot", "user", 1)
        await manager.flush()
        memory_path = path / "emotion/bot/memory.json"
        before = memory_path.read_bytes()
        manager._memory.add_interaction("bot", "user", "hello", "reply", 9, {}, 0)
        manager._store.touch_memory_dirty("bot")
        replace = os.replace

        def fail_memory(source, target):
            if Path(target) == memory_path:
                raise OSError("injected memory replace failure")
            return replace(source, target)

        with patch("os.replace", fail_memory):
            await manager.flush()
        assert memory_path.read_bytes() == before
        assert manager._store.stats()["dirty_bots"] == 1
        await manager.shutdown()
        records = json.loads(memory_path.read_text("utf-8"))["user"]
        assert [record["user_msg"] for record in records] == ["hello"]
        assert manager._store.stats()["dirty_bots"] == 0
