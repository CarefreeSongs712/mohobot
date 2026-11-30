"""线程安全 SQLite 会话池 — 供全局歌曲知识库(matcher/vcpedia)与迁移脚本使用。

pool.py 提供 get_session() / close_all()。与 mohobot/db/sql_database.py 独立的
轻量设施: 线程池 + 每线程独立连接, 避免一块 SQLAlchemy engine 被多线程
并发读取(歌曲库读写量小, 但同步脚本跑在 worker 线程, 匹配器可能被
多个事件循环并发调用)。

用法:
    from mohobot.music_knowledge import pool
    pool.ensure_init(db_folder, db_file)   # 首次调用(幂等)
    with pool.get_session() as db:
        rows = db.query(Song).all()
"""

from __future__ import annotations

import os
import threading
import weakref
from contextlib import contextmanager
from typing import Optional

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from mohobot.music_knowledge.song_database import (
    Base, _configure_sqlite, migrate_song_schema,
)

_lock = threading.RLock()
_engine = None
_SessionLocal: Optional[sessionmaker] = None
_engine_url: str = ""
_leases: dict = {}
_retired: set = set()


def _retire_engine(engine) -> None:
    """Called under _lock; active owners retain the engine until their last use."""
    if _leases.get(engine, 0):
        _retired.add(engine)
    else:
        engine.dispose()


def _release_engine(engine) -> None:
    with _lock:
        count = _leases[engine] - 1
        if count:
            _leases[engine] = count
        else:
            del _leases[engine]
            if engine in _retired:
                _retired.remove(engine)
                engine.dispose()


class _SessionFactoryLease:
    """A bound factory owner plus short leases for its in-flight sessions."""

    def __init__(self, factory):
        self._factory = factory
        self._engine = factory.kw["bind"]
        self._closed = False
        _leases[self._engine] = _leases.get(self._engine, 0) + 1
        self._finalizer = weakref.finalize(self, _release_engine, self._engine)

    @contextmanager
    def __call__(self):
        with _lock:
            if self._closed:
                raise RuntimeError("song database factory lease is closed")
            _leases[self._engine] = _leases.get(self._engine, 0) + 1
        try:
            with self._factory() as session:
                yield session
        finally:
            _release_engine(self._engine)

    def close(self) -> None:
        with _lock:
            self._closed = True
            self._finalizer()


def acquire_session_factory(db_folder: str, db_file: str) -> _SessionFactoryLease:
    """Acquire an explicit owner unaffected by later global database switches."""
    with _lock:
        return _SessionFactoryLease(ensure_init(db_folder, db_file))


def ensure_init(db_folder: str, db_file: str) -> sessionmaker:
    """初始化全局池并返回绑定本次路径的 factory；已有使用者不会随切库漂移。"""
    global _engine, _SessionLocal, _engine_url
    db_folder = os.path.abspath(db_folder)
    os.makedirs(db_folder, exist_ok=True)
    url = f"sqlite:///{os.path.join(db_folder, db_file)}"
    with _lock:
        if _engine is not None and _engine_url == url:
            return _SessionLocal
        if _engine is not None:
            _retire_engine(_engine)
        # 每线程独立连接: 线程池内各线程各持一个, 天然线程安全
        _engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 10},
            pool_pre_ping=True,
        )
        # 与 init_song_db 共用 WAL/忙等待设置: 同步任务写库时匹配器仍可读
        event.listen(_engine, "connect", _configure_sqlite)
        Base.metadata.create_all(bind=_engine)
        migrate_song_schema(_engine)
        _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
        _engine_url = url
        return _SessionLocal


def get_session_if_initialized() -> Session | None:
    """从已发布的连接池取会话，不初始化或切换数据库。"""
    factory = _SessionLocal
    return factory() if factory is not None else None


def get_session() -> Session:
    """获取一个 SQLAlchemy Session(线程内安全; 调用方负责 close/with)。"""
    db = get_session_if_initialized()
    if db is None:
        raise RuntimeError("music_knowledge pool 未初始化, 请先调用 pool.ensure_init()")
    return db


def close_all() -> None:
    """释放连接池(进程退出/换库时调用)。"""
    global _engine, _SessionLocal, _engine_url
    with _lock:
        if _engine is not None:
            _retire_engine(_engine)
            _engine = None
        _SessionLocal = None
        _engine_url = ""
