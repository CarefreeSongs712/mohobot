"""Single-process leases for online replacement of the application's SQLite DB.

Normal pooled connections share admission; a restore drains them and keeps
exclusive admission through snapshot, publication and compensation. This does
not coordinate external SQLite processes or unrelated databases.
"""

from __future__ import annotations

import asyncio
import os
import threading
import weakref
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path


class _SharedAdmission:
    def __init__(self, key):
        self.key = key
        self.active = True


_admissions: ContextVar[tuple[_SharedAdmission, ...]] = ContextVar(
    "database_write_admissions", default=())
_registry: weakref.WeakValueDictionary[str, DatabaseMaintenanceGate] = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


async def settle_database_task(function, *args, **kwargs):
    """A cancelled waiter must not release its lease before its thread exits."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.result()
        raise


class DatabaseMaintenanceBusy(RuntimeError):
    """A synchronous event-loop caller must retry instead of blocking the loop."""


class DatabaseMaintenanceGate:
    def __init__(self, key: str):
        self.key = key
        self._condition = threading.Condition()
        self._active = 0
        self._waiting = 0
        self._exclusive = False
        self._async_waiters = set()

    @staticmethod
    def _check_wait_thread():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        raise DatabaseMaintenanceBusy("数据库正在维护，请在线程中等待或稍后重试")

    def acquire_shared(self):
        with self._condition:
            while self._exclusive or (self._waiting and not any(
                    lease.active and lease.key == self.key for lease in _admissions.get())):
                self._check_wait_thread()
                self._condition.wait()
            self._active += 1

    def release_shared(self):
        with self._condition:
            if self._active <= 0:
                raise RuntimeError("unbalanced database shared lease")
            self._active -= 1
            self._notify_locked()

    def acquire_exclusive(self):
        if any(lease.active and lease.key == self.key for lease in _admissions.get()):
            raise RuntimeError("cannot restore inside a database write lease")
        with self._condition:
            self._waiting += 1
            try:
                while self._exclusive or self._active:
                    self._check_wait_thread()
                    self._condition.wait()
                self._exclusive = True
            finally:
                self._waiting -= 1
                self._notify_locked()

    def release_exclusive(self):
        with self._condition:
            if not self._exclusive:
                raise RuntimeError("unbalanced database exclusive lease")
            self._exclusive = False
            self._notify_locked()

    @staticmethod
    def _wake_waiter(future):
        if not future.done():
            future.set_result(None)

    def _notify_locked(self):
        self._condition.notify_all()
        for loop, future in tuple(self._async_waiters):
            try:
                loop.call_soon_threadsafe(self._wake_waiter, future)
            except RuntimeError:  # A closed loop must not retain an orphan.
                self._async_waiters.discard((loop, future))

    async def _acquire_async(self, *, exclusive):
        # Pure admission waits use Futures, never default-executor threads: a
        # backlog of new turns must not starve an accepted turn's DB worker.
        if exclusive and any(lease.active and lease.key == self.key
                             for lease in _admissions.get()):
            raise RuntimeError("cannot restore inside a database write lease")
        loop = asyncio.get_running_loop()
        pending = False
        if exclusive:
            with self._condition:
                self._waiting += 1
                pending = True
        try:
            while True:
                with self._condition:
                    if exclusive:
                        if not self._exclusive and not self._active:
                            self._exclusive = True
                            self._waiting -= 1
                            pending = False
                            self._notify_locked()
                            return
                    elif not self._exclusive and (not self._waiting or any(
                            lease.active and lease.key == self.key
                            for lease in _admissions.get())):
                        self._active += 1
                        return
                    future = loop.create_future()
                    self._async_waiters.add((loop, future))
                try:
                    await future
                finally:
                    with self._condition:
                        self._async_waiters.discard((loop, future))
        finally:
            if pending:
                with self._condition:
                    self._waiting -= 1
                    self._notify_locked()

    @contextmanager
    def shared(self):
        self.acquire_shared()
        lease = _SharedAdmission(self.key)
        token = _admissions.set((*_admissions.get(), lease))
        try:
            yield
        finally:
            lease.active = False
            _admissions.reset(token)
            self.release_shared()

    @asynccontextmanager
    async def shared_async(self):
        await self._acquire_async(exclusive=False)
        lease = _SharedAdmission(self.key)
        token = _admissions.set((*_admissions.get(), lease))
        try:
            yield
        finally:
            lease.active = False
            _admissions.reset(token)
            self.release_shared()

    @asynccontextmanager
    async def exclusive_async(self):
        await self._acquire_async(exclusive=True)
        try:
            yield
        finally:
            self.release_exclusive()


def database_gate(path: str | Path) -> DatabaseMaintenanceGate:
    key = os.path.normcase(str(Path(path).resolve()))
    with _registry_lock:
        gate = _registry.get(key)
        if gate is None:
            gate = _registry[key] = DatabaseMaintenanceGate(key)
        return gate
