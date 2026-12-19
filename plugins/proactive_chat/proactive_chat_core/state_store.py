"""主动聊天的按会话 SQLite 状态；不与对话轮次数据库混用。

每个操作在线程中打开并关闭自己的连接，写操作由 SQLite 事务串行化。
取消调用方不会遗弃工作：在途线程任务保留到完成，close() 会排空它们。
旧 state.json 只在首次初始化时读取，导入与完成标志在同一事务提交。
"""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
import threading
import weakref
from copy import deepcopy
from contextlib import closing
from pathlib import Path
from typing import Callable

from loguru import logger

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sessions ("
    "bot_id TEXT NOT NULL, user_id TEXT NOT NULL, payload TEXT NOT NULL, "
    "revision INTEGER NOT NULL, next_trigger_time REAL, auto_trigger_at REAL, "
    "PRIMARY KEY (bot_id, user_id))",
    "CREATE INDEX IF NOT EXISTS sessions_next_trigger ON sessions(next_trigger_time) "
    "WHERE next_trigger_time IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS sessions_auto_trigger ON sessions(auto_trigger_at) "
    "WHERE auto_trigger_at IS NOT NULL",
)


# 同一状态库的初始化（PRAGMA/schema/旧状态导入）按路径串行；两个进程内
# store 实例并发初始化时，journal_mode/schema 竞争会被 SQLite 报为 locked。
_init_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
_init_locks_guard = threading.Lock()


def _init_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _init_locks_guard:
        lock = _init_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _init_locks[key] = lock
        return lock


def _parts(key: str) -> tuple[str, str]:
    bot_id, sep, user_id = str(key).partition(":")
    if not sep or not bot_id or not user_id:
        raise ValueError(f"无效的主动聊天会话键: {key!r}")
    return bot_id, user_id


def _due_value(entry: dict, name: str) -> float | None:
    value = entry.get(name)
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


class ProactiveStateStore:
    """即时事务持久化；所有阻塞存储工作均通过 asyncio.to_thread 执行。"""

    def __init__(self, legacy_path: str | Path):
        self.legacy_path = Path(legacy_path)
        self.path = self.legacy_path.with_suffix(".sqlite3")
        self._pending: set[asyncio.Task] = set()
        self._closing = False
        self._closed = False
        self._initialized = False
        self._init_lock = _init_lock_for(self.legacy_path)
        self._drain_task: asyncio.Task | None = None
        self._key_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()

    async def _run(self, fn: Callable, *args, lock: asyncio.Lock | None = None):
        if self._closing or self._closed:
            raise RuntimeError("主动聊天状态存储已关闭")

        async def work():
            if lock is None:
                return await asyncio.to_thread(fn, *args)
            # 同会话按协程提交顺序进入线程；锁归自有任务持有，调用方取消不放行后继。
            async with lock:
                return await asyncio.to_thread(fn, *args)

        task = asyncio.create_task(work(), name="proactive-state-io")
        self._pending.add(task)
        detached = False
        reported = False

        def _done(completed):
            nonlocal reported
            self._pending.discard(completed)
            if not completed.cancelled():
                error = completed.exception()
                if detached and error is not None and not reported:
                    reported = True
                    logger.opt(exception=error).error("[主动消息] 调用取消后状态存储工作失败")

        task.add_done_callback(_done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            detached = True
            if task.done():
                _done(task)  # 完成与取消竞态下也报告，且最多一次。
            raise

    async def close(self) -> None:
        self._closing = True
        if self._drain_task is None:
            self._drain_task = asyncio.create_task(self._drain(), name="proactive-state-close")
        # close 本身被取消也必须先排空；多个关闭调用共享同一个自有任务。
        cancelled = False
        while not self._drain_task.done():
            try:
                await asyncio.shield(self._drain_task)
            except asyncio.CancelledError:
                cancelled = True
        self._drain_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _drain(self) -> None:
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        self._closed = True

    def _initialize_with_retry(self, conn: sqlite3.Connection) -> None:
        for attempt in range(5):
            try:
                self._initialize(conn)
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if attempt == 4:
                    raise
                # 初始化失败时 _initialize 已回滚；短暂退避后重试同一连接。
                time.sleep(0.02 * (attempt + 1))

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self, conn: sqlite3.Connection) -> None:
        # WAL 模式持久化于数据库；已有模式不重复切换，避免活跃读写时竞争。
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _SCHEMA:
                conn.execute(statement)
            imported = conn.execute("SELECT value FROM metadata WHERE key='initialized'").fetchone()
            if imported is None:
                conn.execute("INSERT OR IGNORE INTO metadata VALUES ('revision', '0')")
                self._import_legacy(conn)
                conn.execute("INSERT INTO metadata VALUES ('initialized', '1')")
            elif imported[0] != "1":
                raise ValueError("不支持的主动聊天状态数据库版本")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def _import_legacy(self, conn: sqlite3.Connection) -> None:
        try:
            text = self.legacy_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        state = json.loads(text)
        if not isinstance(state, dict) or state.get("version", 1) != 1:
            raise ValueError("不支持的主动聊天旧状态格式/版本；原文件保持不变")
        sessions = state.get("sessions", {})
        if not isinstance(sessions, dict):
            raise ValueError("主动聊天旧状态 sessions 必须是对象；原文件保持不变")
        for key, entry in sessions.items():
            _parts(key)
            if not isinstance(entry, dict):
                # 与原启动维护一致，丢弃非会话值；不更改旧文件。
                continue
            self._save(conn, key, entry)

    @staticmethod
    def _snapshot(row) -> dict | None:
        if row is None:
            return None
        entry = json.loads(row["payload"])
        entry["_revision"] = row["revision"]
        return entry

    def _save(self, conn: sqlite3.Connection, key: str, entry: dict) -> dict:
        bot_id, user_id = _parts(key)
        data = {name: value for name, value in entry.items() if name != "_revision"}
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        revision = int(conn.execute("SELECT value FROM metadata WHERE key='revision'").fetchone()[0]) + 1
        conn.execute("UPDATE metadata SET value=? WHERE key='revision'", (str(revision),))
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(bot_id, user_id) DO UPDATE SET "
            "payload=excluded.payload, revision=excluded.revision, "
            "next_trigger_time=excluded.next_trigger_time, auto_trigger_at=excluded.auto_trigger_at",
            (bot_id, user_id, payload, revision,
             _due_value(data, "next_trigger_time"), _due_value(data, "auto_trigger_at")),
        )
        return dict(data, _revision=revision)

    def _operation(self, fn: Callable, write: bool = False):
        with closing(self._connect()) as conn:
            if not self._initialized:
                with self._init_lock:
                    if not self._initialized:
                        self._initialize_with_retry(conn)
                        self._initialized = True
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            transaction_lock = getattr(fn, "_transaction_lock", None)
            if transaction_lock is not None:
                transaction_lock.acquire()
            try:
                result = fn(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
            finally:
                if transaction_lock is not None:
                    transaction_lock.release()

    def _key_lock(self, parts: tuple[str, str]) -> asyncio.Lock:
        lock = self._key_locks.get(parts)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks[parts] = lock
        return lock

    async def get(self, key: str) -> dict | None:
        parts = _parts(key)
        # 所有权检查必须等同会话此前接收的写入提交；WAL 的旧快照不能
        # 把尚未落盘的来信误判为“用户未回复”。其他会话仍可独立读取。
        return await self._run(self._operation, lambda conn: self._snapshot(conn.execute(
            "SELECT payload, revision FROM sessions WHERE bot_id=? AND user_id=?", parts,
        ).fetchone()), lock=self._key_lock(parts))

    async def read_all(self) -> dict[str, dict]:
        return await self._run(self._operation, self._all)

    def _all(self, conn: sqlite3.Connection) -> dict[str, dict]:
        return {f"{row['bot_id']}:{row['user_id']}": self._snapshot(row)
                for row in conn.execute("SELECT bot_id, user_id, payload, revision FROM sessions")}

    async def due(self, now: float) -> tuple[list[str], list[str]]:
        def _query(conn):
            due = [f"{row[0]}:{row[1]}" for row in conn.execute(
                "SELECT bot_id, user_id FROM sessions "
                "WHERE next_trigger_time IS NOT NULL AND next_trigger_time<=? "
                "ORDER BY next_trigger_time, bot_id, user_id", (now,),
            )]
            auto = [f"{row[0]}:{row[1]}" for row in conn.execute(
                "SELECT bot_id, user_id FROM sessions "
                "WHERE auto_trigger_at IS NOT NULL AND auto_trigger_at<=? "
                "ORDER BY bot_id, user_id", (now,),
            )]
            return due, auto
        return await self._run(self._operation, _query)

    async def mutate(self, key: str, fn: Callable[[dict], None], *,
                     expected_revision: int | None = None,
                     guard: Callable[[], bool] | None = None,
                     transaction_lock=None) -> dict | None:
        parts = _parts(key)

        def _update(conn):
            before = self._snapshot(conn.execute(
                "SELECT payload, revision FROM sessions WHERE bot_id=? AND user_id=?", parts,
            ).fetchone())
            if guard is not None and not guard():
                return None
            if expected_revision is not None and (
                before is None or before["_revision"] != expected_revision
            ):
                return None
            # 兼容现有纯状态更新函数，但只暴露目标会话，不载入其他行。
            sessions = {key: dict(before)} if before is not None else {}
            state = {"version": 1, "sessions": sessions}
            fn(state)
            entry = state["sessions"].get(key)
            if not isinstance(entry, dict):
                conn.execute("DELETE FROM sessions WHERE bot_id=? AND user_id=?", parts)
                return None
            return self._save(conn, key, entry)

        if transaction_lock is not None:
            _update._transaction_lock = transaction_lock
        return await self._run(self._operation, _update, True, lock=self._key_lock(parts))

    async def mutate_all(self, fn: Callable[[dict], None]) -> dict:
        """仅用于启动/批量维护和测试装配；普通消息/单任务不得调用。"""
        def _update(conn):
            before = self._all(conn)
            state = {"version": 1, "sessions": deepcopy(before)}
            fn(state)
            sessions = state.get("sessions", {})
            if not isinstance(sessions, dict):
                raise ValueError("主动聊天会话维护必须返回 sessions 对象")
            for key in before.keys() - sessions.keys():
                conn.execute("DELETE FROM sessions WHERE bot_id=? AND user_id=?", _parts(key))
            for key, entry in tuple(sessions.items()):
                if not isinstance(entry, dict):
                    conn.execute("DELETE FROM sessions WHERE bot_id=? AND user_id=?", _parts(key))
                    sessions.pop(key)
                elif entry != before.get(key):
                    sessions[key] = self._save(conn, key, entry)
            return state
        return await self._run(self._operation, _update, True)
