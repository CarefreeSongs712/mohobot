"""审核面板 history 解析缓存的落盘存储(SQLite)。

只保存 loader 的可再生缓存(解析行、消息 ID、引用索引与每文件摘要), 不保存
审核结论(那是 data/review.db)。一个条目对应一个 history 文件:

- ``load_files`` 只读 ``files`` 表(元数据 + 摘要 + 搜索文本), 冷启动的开销
  与 history 行数无关;
- ``load_entry`` 在文件需要增量解析时才读出该文件的完整索引, ``load_rows``
  只读已发布的行(搜索用), 两者都不改动其它文件;
- ``write_entries`` 按文件整体替换条目, 一次事务只涉及有增量的文件。

文件损坏或版本不符时由 ``open`` 清空重建。旧的单文件 JSON sidecar 不是
SQLite 库, 同样按损坏处理。所有异常都抛 ``CacheStoreError``, 调用方按
"无缓存"继续(冷解析兜底)。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

_SQLITE_MAGIC = b"SQLite format 3\x00"
_TABLES = ("files", "cache_rows", "bot_mids", "meta")
_FILE_COLUMNS = (
    "id", "path", "mtime", "mtime_ns", "ctime_ns", "change_ns", "size", "offset",
    "inode", "tail_anchor", "head_anchor", "prefix_digest", "bots",
    "bot_self_ids", "summary", "mid_ids", "search_text",
)
_VALUE_COLUMNS = _FILE_COLUMNS[2:]
_ROW_COLUMNS = (
    "position", "ord", "kind", "mid", "uid", "nick", "text", "image_url",
    "time", "bot", "source", "ats", "replies",
)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS files ("
    "id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, mtime REAL NOT NULL, "
    "mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, change_ns INTEGER NOT NULL, "
    "size INTEGER NOT NULL, offset INTEGER NOT NULL, inode INTEGER NOT NULL, "
    "tail_anchor BLOB NOT NULL, head_anchor BLOB NOT NULL, prefix_digest TEXT NOT NULL, "
    "bots TEXT NOT NULL, bot_self_ids TEXT NOT NULL, summary TEXT NOT NULL, "
    "mid_ids BLOB NOT NULL, search_text TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS cache_rows ("
    "file INTEGER NOT NULL, position INTEGER NOT NULL, ord INTEGER, "
    "kind TEXT NOT NULL, mid TEXT NOT NULL, uid TEXT NOT NULL, nick TEXT NOT NULL, "
    "text TEXT NOT NULL, image_url TEXT NOT NULL, time INTEGER NOT NULL, "
    "bot TEXT NOT NULL, source TEXT NOT NULL, ats TEXT, replies TEXT, "
    "PRIMARY KEY (file, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS bot_mids ("
    "file INTEGER NOT NULL, mid TEXT NOT NULL, bot TEXT NOT NULL, "
    "PRIMARY KEY (file, mid, bot)) WITHOUT ROWID",
)


class CacheStoreError(Exception):
    """缓存库不可用; 调用方按无缓存处理。"""


class LoaderCacheStore:
    """loader 解析缓存的按文件存储。实例方法内部串行, 可从任意线程调用。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # ── 打开 / 版本 ──────────────────────────────────────────

    def open(self) -> None:
        """打开并校验结构; 版本不符或损坏时清空重建(缓存可再生)。"""
        with self._lock:
            if self._conn is not None:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                conn = self._connect()
                try:
                    version = self._read_version(conn)
                    if version != SCHEMA_VERSION:
                        self._wipe(conn)
                    self._create(conn)
                except sqlite3.Error:
                    conn.close()
                    self._discard_file()
                    conn = self._connect()
                    self._create(conn)
                self._conn = conn
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise CacheStoreError(f"缓存库无法打开: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        # 旧版 JSON sidecar / 写坏的文件都不是 SQLite 库: 头部不符即删除重建。
        try:
            with open(self.path, "rb") as fh:
                if fh.read(16) != _SQLITE_MAGIC:
                    self._discard_file()
        except FileNotFoundError:
            pass
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _discard_file(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(str(self.path) + suffix)
            except OSError:
                pass

    @staticmethod
    def _create(conn: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()

    @staticmethod
    def _read_version(conn: sqlite3.Connection) -> int | None:
        names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not set(_TABLES) <= names:
            return None
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        try:
            return int(row[0]) if row else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _wipe(conn: sqlite3.Connection) -> None:
        for table in _TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")

    # ── 读 ───────────────────────────────────────────────────

    @staticmethod
    def _decode(row: tuple) -> dict[str, Any]:
        entry = {"id": row[0], "path": row[1]}
        entry.update(zip(_VALUE_COLUMNS, row[2:]))
        entry["bots"] = json.loads(entry["bots"] or "[]")
        entry["bot_self_ids"] = json.loads(entry["bot_self_ids"] or "{}")
        summary = entry["summary"]
        entry["summary"] = json.loads(summary) if isinstance(summary, str) else {}
        mids = entry["mid_ids"] or b""
        entry["mid_ids"] = mids if isinstance(mids, bytes) else bytes(mids)
        return entry

    def _file_id(self, conn: sqlite3.Connection, path: str) -> int | None:
        row = conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
        return int(row[0]) if row else None

    def load_files(self) -> dict[str, dict[str, Any]]:
        """全部条目的元数据与摘要(不含行): {相对路径: 条目}。"""
        columns = ", ".join(_FILE_COLUMNS)
        with self._lock:
            try:
                rows = self._conn.execute(f"SELECT {columns} FROM files").fetchall()
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存库读取失败: {exc}") from exc
            entries = (self._decode(row) for row in rows)
            return {entry["path"]: entry for entry in entries}

    def _load_rows(self, path: str, *, published_only: bool) -> tuple[int, Any]:
        columns = ", ".join(_ROW_COLUMNS)
        clause = " AND ord IS NOT NULL" if published_only else ""
        file_id = self._file_id(self._conn, path)
        if file_id is None:
            return file_id, None
        cursor = self._conn.execute(
            f"SELECT {columns} FROM cache_rows WHERE file = ?{clause} ORDER BY ord",
            (file_id,),
        )
        return file_id, cursor

    def load_rows(self, path: str) -> list[list] | None:
        """某个条目已发布的行(按会话顺序), 不构建索引; 条目不存在返回 None。"""
        with self._lock:
            try:
                _file_id, cursor = self._load_rows(path, published_only=True)
                if cursor is None:
                    return None
                return [
                    [item[2], item[3], item[4], item[5], item[6], item[7], item[8],
                     item[9], item[10], item[0]]
                    for item in cursor
                ]
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存行读取失败({path}): {exc}") from exc

    def load_entry(self, path: str) -> dict[str, Any] | None:
        """单个条目的全部内容(含行、待定行、引用、消息 ID); 不存在返回 None。"""
        columns = ", ".join(_FILE_COLUMNS)
        with self._lock:
            try:
                row = self._conn.execute(
                    f"SELECT {columns} FROM files WHERE path = ?", (path,)
                ).fetchone()
                if row is None:
                    return None
                entry = self._decode(row)
                file_id, cursor = self._load_rows(path, published_only=False)
                published: list[list] = []
                pending: list[list] = []
                references: list[list] = []
                for item in cursor:
                    fields = [item[2], item[3], item[4], item[5], item[6], item[7],
                              item[8], item[9], item[10], item[0]]
                    (published if item[1] is not None else pending).append(fields)
                    if item[11] is not None or item[12] is not None:
                        references.append([
                            item[0], json.loads(item[11] or "[]"),
                            json.loads(item[12] or "[]"),
                        ])
                by_bot: dict[str, list[str]] = {}
                for mid, bot in self._conn.execute(
                    "SELECT mid, bot FROM bot_mids WHERE file = ?", (file_id,)
                ):
                    by_bot.setdefault(bot, []).append(mid)
            except (sqlite3.Error, ValueError, TypeError) as exc:
                raise CacheStoreError(f"缓存条目读取失败({path}): {exc}") from exc
        entry["rows"] = published
        entry["pending_rows"] = pending
        entry["references"] = references
        entry["bot_mids_by_bot"] = {b: m for b, m in by_bot.items() if b}
        entry["bot_mids"] = [m for b, m in by_bot.items() for m in m]
        return entry

    # ── 写 ───────────────────────────────────────────────────

    def write_entries(self, entries: list[dict[str, Any]]) -> None:
        """整体替换给定条目; 任一条失败则整个事务回滚。"""
        if not entries:
            return
        file_sql = (
            "INSERT INTO files (" + ", ".join(_FILE_COLUMNS) + ") VALUES ("
            + ", ".join("?" * len(_FILE_COLUMNS)) + ") "
            "ON CONFLICT(path) DO UPDATE SET "
            + ", ".join(f"{column} = excluded.{column}" for column in _VALUE_COLUMNS)
        )
        row_sql = (
            "INSERT INTO cache_rows (file, " + ", ".join(_ROW_COLUMNS) + ") VALUES ("
            + ", ".join("?" * (len(_ROW_COLUMNS) + 1)) + ")"
        )
        with self._lock:
            try:
                with self._conn as conn:
                    for entry in entries:
                        path = entry["path"]
                        file_id = self._file_id(conn, path)
                        conn.execute(file_sql, (file_id, path) + self._file_values(entry))
                        if file_id is None:
                            file_id = self._file_id(conn, path)
                        conn.execute("DELETE FROM cache_rows WHERE file = ?", (file_id,))
                        conn.execute("DELETE FROM bot_mids WHERE file = ?", (file_id,))
                        targets = {item[0]: item for item in entry["references"]}
                        conn.executemany(
                            row_sql,
                            (
                                [file_id] + values
                                for values in self._row_values(entry, targets)
                            ),
                        )
                        conn.executemany(
                            "INSERT OR IGNORE INTO bot_mids (file, mid, bot) VALUES (?, ?, ?)",
                            ((file_id, mid, bot) for mid, bot in self._mid_values(entry)),
                        )
            except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise CacheStoreError(f"缓存条目写入失败: {exc}") from exc

    @staticmethod
    def _file_values(entry: dict[str, Any]) -> tuple:
        summary = entry["summary"]
        return (
            entry["mtime"], entry["mtime_ns"], entry["ctime_ns"],
            entry["change_ns"], entry["size"], entry["offset"], entry["inode"],
            entry["tail_anchor"], entry["head_anchor"], entry["prefix_digest"],
            json.dumps(entry["bots"], ensure_ascii=False),
            json.dumps(entry["bot_self_ids"], ensure_ascii=False),
            json.dumps(summary, ensure_ascii=False, sort_keys=True),
            entry["mid_ids"], entry["search_text"],
        )

    @staticmethod
    def _row_values(entry: dict[str, Any], targets: dict[int, list]):
        """行条目 ``[kind, mid, uid, nick, text, image_url, time, bot, source, position]`` → 表行。

        ``ord`` 是已发布行在 ``rows`` 里的下标(即 loader 的 slot), 待定行为 NULL。
        """

        def values(item: list, ord_: int | None) -> list:
            position = item[9]
            target = targets.get(position)
            text = lambda value: "" if value is None else value  # noqa: E731
            return [
                position, ord_,
                text(item[0]), text(item[1]), text(item[2]), text(item[3]),
                text(item[4]), text(item[5]), item[6] or 0, text(item[7]),
                text(item[8]),
                json.dumps(target[1], ensure_ascii=False) if target else None,
                json.dumps(target[2], ensure_ascii=False) if target else None,
            ]

        for ord_, item in enumerate(entry.get("rows") or ()):
            yield values(item, ord_)
        for item in entry.get("pending_rows") or ():
            yield values(item, None)

    @staticmethod
    def _mid_values(entry: dict[str, Any]):
        by_bot = entry.get("bot_mids_by_bot") or {}
        values = [(mid, bot) for bot, mids in by_bot.items() for mid in mids]
        attributed = {mid for mid, _bot in values}
        values.extend((mid, "") for mid in entry.get("bot_mids") or ()
                      if mid not in attributed)
        return values

    def delete_entries(self, paths: list[str]) -> None:
        if not paths:
            return
        with self._lock:
            try:
                with self._conn as conn:
                    for path in paths:
                        conn.execute(
                            "DELETE FROM cache_rows WHERE file = "
                            "(SELECT id FROM files WHERE path = ?)", (path,)
                        )
                        conn.execute(
                            "DELETE FROM bot_mids WHERE file = "
                            "(SELECT id FROM files WHERE path = ?)", (path,)
                        )
                        conn.execute("DELETE FROM files WHERE path = ?", (path,))
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存条目删除失败: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
