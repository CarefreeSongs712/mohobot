"""审核缓存库的测试辅助(issue #236 起解析缓存是按文件存取的 SQLite 库)。

读取与改写都走生产代码同一个 LoaderCacheStore, 版本号与跨条目复制直接用
SQL —— 测试里需要模拟"旧版本"和"被篡改"的缓存。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from review.cache_store import SCHEMA_VERSION, LoaderCacheStore


def _open(cache: Path) -> LoaderCacheStore:
    store = LoaderCacheStore(cache)
    store.open()
    return store


def cache_version(cache: Path) -> int:
    with closing(sqlite3.connect(str(cache))) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    return int(row[0]) if row else 0


def set_cache_version(cache: Path, version: int) -> None:
    """模拟旧版本缓存: 下次打开时整库作废、从 history 重建。"""
    assert cache_version(cache) == SCHEMA_VERSION
    with closing(sqlite3.connect(str(cache))) as conn, conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'version'", (str(version),))


def cache_files(cache: Path) -> dict[str, dict[str, Any]]:
    """{相对路径: 元数据与摘要}, 不含行。"""
    store = _open(cache)
    try:
        return store.load_files()
    finally:
        store.close()


def cache_entry(cache: Path, rel: str) -> dict[str, Any] | None:
    """单个条目的全部内容(含 rows / pending_rows / references / bot_mids)。"""
    store = _open(cache)
    try:
        return store.load_entry(rel)
    finally:
        store.close()


def write_cache_entry(cache: Path, entry: dict[str, Any]) -> None:
    """整体替换一个条目(测试用来篡改或复制缓存)。"""
    store = _open(cache)
    try:
        store.write_entries([entry])
    finally:
        store.close()
