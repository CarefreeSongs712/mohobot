"""审核面板 history 解析缓存的落盘存储(SQLite)。

只保存 loader 的可再生缓存(解析行、消息 ID、引用索引与每文件摘要), 不保存
审核结论(那是 data/review.db)。一个条目对应一个 history 文件:

- ``load_files`` 只读 ``files`` 表的元数据与摘要(逐条校验摘要后丢弃搜索
  文本), 冷启动的常驻内存与 history 行数无关;
- ``load_entry`` 在文件需要增量解析时才读出该文件的完整索引, ``load_rows``
  只读已发布的行(搜索用), 两者都不改动其它文件;
- ``write_entries`` 按文件整体替换条目并带上单调 revision, 旧快照不能
  覆盖更新的写入; 一次事务只涉及有增量的文件。

文件损坏或版本不符时由 ``open`` 清空重建。旧的单文件 JSON sidecar 不是
SQLite 库, 同样按损坏处理。所有异常都抛 ``CacheStoreError``, 调用方按
"无缓存"继续(冷解析兜底)。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2

_SQLITE_MAGIC = b"SQLite format 3\x00"
_TABLES = ("files", "cache_rows", "bot_mids", "meta")
_FILE_COLUMNS = (
    "id", "path", "mtime", "mtime_ns", "ctime_ns", "change_ns", "size", "offset",
    "inode", "tail_anchor", "head_anchor", "prefix_digest", "bots",
    "bot_self_ids", "summary", "mid_ids", "search_text", "revision",
    "config_digest", "deleted", "files_digest", "published_digest", "rows_digest",
)
_VALUE_COLUMNS = _FILE_COLUMNS[2:]
_FILES_DIGEST_COLUMNS = tuple(
    column for column in _FILE_COLUMNS
    if column not in ("id", "deleted", "files_digest", "published_digest", "rows_digest")
)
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
    "mid_ids BLOB NOT NULL, search_text TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, "
    "config_digest TEXT NOT NULL DEFAULT '', deleted INTEGER NOT NULL DEFAULT 0, "
    "files_digest TEXT NOT NULL DEFAULT '', published_digest TEXT NOT NULL DEFAULT '', "
    "rows_digest TEXT NOT NULL DEFAULT '')",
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


def _digest_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes__": base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"不可序列化的缓存值: {type(value).__name__}")


def _digest_value(value: Any) -> str:
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=_digest_default,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_digest_value(value: Any) -> Any:
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return value


def _sort_raw_rows(rows: list[list]) -> list[list]:
    return sorted(rows, key=lambda row: (
        row[1] is None, row[1] if row[1] is not None else -1, row[0],
    ))


def _text_digest_from_texts(texts: list[str]) -> str:
    hasher = hashlib.sha256()
    for index, text in enumerate(texts):
        if index:
            hasher.update(b"\n")
        hasher.update(text.lower().encode("utf-8"))
    return hasher.hexdigest()


def _text_digest_from_search_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
                for attempt in range(2):
                    try:
                        conn = self._connect()
                        try:
                            version = self._read_version(conn)
                            if version != SCHEMA_VERSION:
                                self._wipe(conn)
                            self._create(conn)
                        except sqlite3.Error:
                            conn.close()
                            raise
                        self._conn = conn
                        return
                    except sqlite3.Error:
                        self._discard_file()
                        if attempt == 1:
                            raise
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise CacheStoreError(f"缓存库无法打开: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        # 旧版 JSON sidecar / 写坏的文件都不是 SQLite 库: 头部不符即删除重建。
        # 先关闭探测用的文件句柄再删除, Windows 上打开中的文件不能 unlink。
        header: bytes | None = None
        try:
            with open(self.path, "rb") as fh:
                header = fh.read(16)
        except FileNotFoundError:
            pass
        if header is not None and header != _SQLITE_MAGIC:
            self._discard_file()
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            conn.close()
            raise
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

    # ── 摘要 / 行校验 ────────────────────────────────────────

    @staticmethod
    def _load_json(raw: Any, label: str, expected: type) -> Any:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CacheStoreError(f"缓存字段 {label} 损坏: {exc}") from exc
        if not isinstance(value, expected):
            raise CacheStoreError(f"缓存字段 {label} 类型非法")
        return value

    @staticmethod
    def _validate_summary(summary: Any) -> dict[str, Any]:
        if not isinstance(summary, dict):
            raise CacheStoreError("缓存摘要不是对象")
        required = (
            "row_count", "rows_with_mid", "dup_keys", "last_ts", "display_name",
            "mid_others", "nomid", "nomid_keys", "exempt",
        )
        if any(key not in summary for key in required):
            raise CacheStoreError("缓存摘要缺少字段")
        for key in ("row_count", "rows_with_mid", "dup_keys"):
            value = summary[key]
            if type(value) is not int or value < 0:
                raise CacheStoreError(f"缓存摘要 {key} 非法")
        if type(summary["last_ts"]) is not int:
            raise CacheStoreError("缓存摘要 last_ts 非法")
        if not isinstance(summary["display_name"], str):
            raise CacheStoreError("缓存摘要 display_name 非法")
        for key in ("mid_others", "nomid"):
            value = summary[key]
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise CacheStoreError(f"缓存摘要 {key} 非法")
        nomid_keys = summary["nomid_keys"]
        if not isinstance(nomid_keys, list):
            raise CacheStoreError("缓存摘要 nomid_keys 非法")
        for item in nomid_keys:
            if (not isinstance(item, (list, tuple)) or len(item) != 4
                    or type(item[0]) is not int or not isinstance(item[1], str)
                    or not isinstance(item[2], str)
                    or type(item[3]) is not int or item[3] < 1):
                raise CacheStoreError("缓存摘要 nomid_keys 条目非法")
        exempt = summary["exempt"]
        if not isinstance(exempt, dict) or not all(
            isinstance(key, str) and type(value) is int and value >= 1
            for key, value in exempt.items()
        ):
            raise CacheStoreError("缓存摘要 exempt 非法")
        return summary

    @staticmethod
    def _validate_row(item: tuple, *, require_ord: bool) -> None:
        if len(item) != len(_ROW_COLUMNS):
            raise CacheStoreError("缓存行列数非法")
        if type(item[0]) is not int or item[0] < 0:
            raise CacheStoreError("缓存行 position 非法")
        if item[1] is None:
            if require_ord:
                raise CacheStoreError("已发布缓存行缺少 ord")
        elif type(item[1]) is not int or item[1] < 0:
            raise CacheStoreError("缓存行 ord 非法")
        for index in (2, 3, 4, 5, 6, 7, 9, 10):
            if not isinstance(item[index], str):
                raise CacheStoreError("缓存行文本字段类型非法")
        if type(item[8]) is not int:
            raise CacheStoreError("缓存行 time 非法")
        if (item[11] is None) != (item[12] is None):
            raise CacheStoreError("缓存行引用索引不完整")
        for index, label in ((11, "ats"), (12, "replies")):
            if item[index] is not None:
                values = LoaderCacheStore._load_json(item[index], label, list)
                if not all(isinstance(value, str) for value in values):
                    raise CacheStoreError(f"缓存行 {label} 非法")

    @staticmethod
    def _decode(row: tuple) -> dict[str, Any]:
        try:
            if not isinstance(row[1], str) or type(row[0]) is not int:
                raise CacheStoreError("缓存条目身份非法")
            entry = {"id": row[0], "path": row[1]}
            entry.update(zip(_VALUE_COLUMNS, row[2:]))
            if len(entry) != len(_FILE_COLUMNS):
                raise CacheStoreError("缓存条目列数非法")
            if not isinstance(entry["mtime"], (int, float)) or isinstance(entry["mtime"], bool):
                raise CacheStoreError("缓存条目 mtime 非法")
            for key in ("mtime_ns", "ctime_ns", "change_ns", "size", "offset", "inode"):
                if type(entry[key]) is not int:
                    raise CacheStoreError(f"缓存条目 {key} 非法")
            for key in ("tail_anchor", "head_anchor"):
                value = entry[key]
                if isinstance(value, memoryview):
                    entry[key] = bytes(value)
                elif value is None:
                    entry[key] = b""
                elif not isinstance(value, (bytes, str)):
                    raise CacheStoreError(f"缓存条目 {key} 非法")
            if not isinstance(entry["prefix_digest"], str):
                raise CacheStoreError("缓存条目 prefix_digest 非法")
            bots = LoaderCacheStore._load_json(
                entry["bots"] if entry["bots"] is not None else "[]", "bots", list,
            )
            if not all(isinstance(x, str) for x in bots):
                raise CacheStoreError("缓存条目 bots 非法")
            bot_self_ids = LoaderCacheStore._load_json(
                entry["bot_self_ids"] if entry["bot_self_ids"] is not None else "{}",
                "bot_self_ids", dict,
            )
            if not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in bot_self_ids.items()
            ):
                raise CacheStoreError("缓存条目 bot_self_ids 非法")
            raw_summary = entry["summary"]
            if not isinstance(raw_summary, str):
                raise CacheStoreError("缓存条目 summary 类型非法")
            summary = LoaderCacheStore._validate_summary(
                LoaderCacheStore._load_json(raw_summary, "summary", dict),
            )
            mids = entry["mid_ids"]
            if isinstance(mids, memoryview):
                mids = bytes(mids)
            if not isinstance(mids, bytes) or len(mids) % 8:
                raise CacheStoreError("缓存条目 mid_ids 非法")
            if not isinstance(entry["search_text"], str):
                raise CacheStoreError("缓存条目 search_text 非法")
            if type(entry["revision"]) is not int or entry["revision"] < 0:
                raise CacheStoreError("缓存条目 revision 非法")
            if not isinstance(entry["config_digest"], str):
                raise CacheStoreError("缓存条目 config_digest 非法")
            if type(entry["deleted"]) is not int or entry["deleted"] not in (0, 1):
                raise CacheStoreError("缓存条目 deleted 非法")
            for key in ("files_digest", "published_digest", "rows_digest"):
                value = entry[key]
                if not isinstance(value, str):
                    raise CacheStoreError(f"缓存条目 {key} 非法")
                if entry["deleted"] == 0 and (
                    len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
                ):
                    raise CacheStoreError(f"缓存条目 {key} 非法")
            entry["bots"] = bots
            entry["bot_self_ids"] = bot_self_ids
            entry["summary"] = summary
            entry["mid_ids"] = mids
            return entry
        except CacheStoreError:
            raise
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise CacheStoreError(f"缓存条目解码失败: {exc}") from exc

    @staticmethod
    def _files_digest_from_fields(fields: dict[str, Any]) -> str:
        payload = [
            [column, _normalize_digest_value(fields[column])]
            for column in _FILES_DIGEST_COLUMNS
        ]
        return _digest_value(payload)

    @classmethod
    def _verify_files_digest(cls, entry: dict[str, Any], row: tuple) -> None:
        fields = {
            column: _normalize_digest_value(row[index])
            for index, column in enumerate(_FILE_COLUMNS)
        }
        if cls._files_digest_from_fields(fields) != entry["files_digest"]:
            raise CacheStoreError("缓存条目文件摘要校验失败")

    @staticmethod
    def _verify_search_text(search_text: str, published_raw: list[list]) -> None:
        texts = [row[6] for row in published_raw]
        if _text_digest_from_texts(texts) != _text_digest_from_search_text(search_text):
            raise CacheStoreError("缓存搜索摘要与行内容不一致")

    def _file_id(self, conn: sqlite3.Connection, path: str) -> int | None:
        row = conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
        return int(row[0]) if row else None

    def load_files(self) -> dict[str, dict[str, Any]]:
        """全部有效条目的元数据与摘要(不含行与搜索全文): {相对路径: 条目}。"""
        columns = ", ".join(_FILE_COLUMNS)
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                cursor = self._conn.execute(
                    f"SELECT {columns} FROM files WHERE deleted = 0"
                )
                entries: dict[str, dict[str, Any]] = {}
                for row in cursor:
                    entry = self._decode(row)
                    self._verify_files_digest(entry, row)
                    entry.pop("search_text", None)
                    entries[entry["path"]] = entry
                return entries
            except CacheStoreError:
                raise
            except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise CacheStoreError(f"缓存库读取失败: {exc}") from exc

    def search_files(self, query_lower: str) -> tuple[set[str], set[str]]:
        """返回 (搜索文本命中的相对路径集合, 全部有效条目的相对路径集合)。

        搜索文本只在 SQLite 游标中逐条读取, 不把全部正文复制进常驻内存。
        """
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            matching: set[str] = set()
            persisted: set[str] = set()
            try:
                cursor = self._conn.execute(
                    "SELECT path, search_text FROM files WHERE deleted = 0"
                )
                for path, search_text in cursor:
                    if not isinstance(path, str) or not isinstance(search_text, str):
                        raise CacheStoreError("缓存搜索条目类型非法")
                    persisted.add(path)
                    if query_lower in search_text:
                        matching.add(path)
                return matching, persisted
            except CacheStoreError:
                raise
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存搜索读取失败: {exc}") from exc

    def load_rows(self, path: str) -> list[list] | None:
        """某个条目已发布的行(按会话顺序), 不构建索引; 条目不存在返回 None。"""
        columns = ", ".join(_FILE_COLUMNS)
        row_columns = ", ".join(_ROW_COLUMNS)
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                file_row = self._conn.execute(
                    f"SELECT {columns} FROM files WHERE path = ?", (path,)
                ).fetchone()
                if file_row is None:
                    return None
                entry = self._decode(file_row)
                if entry["deleted"]:
                    return None
                self._verify_files_digest(entry, file_row)
                file_id = entry["id"]
                cursor = self._conn.execute(
                    f"SELECT {row_columns} FROM cache_rows WHERE file = ? "
                    "AND ord IS NOT NULL ORDER BY ord",
                    (file_id,),
                )
                raw_rows: list[list] = []
                rows: list[list] = []
                for item in cursor:
                    self._validate_row(item, require_ord=True)
                    raw = list(item)
                    raw_rows.append(raw)
                    rows.append([
                        item[2], item[3], item[4], item[5], item[6], item[7], item[8],
                        item[9], item[10], item[0],
                    ])
                published_raw = _sort_raw_rows(raw_rows)
                if self._digest_value(published_raw) != entry["published_digest"]:
                    raise CacheStoreError("缓存行摘要校验失败")
                summary = entry["summary"]
                if summary["row_count"] != len(rows):
                    raise CacheStoreError("缓存摘要与已发布行数不一致")
                if summary["rows_with_mid"] != sum(1 for row in rows if row[1]):
                    raise CacheStoreError("缓存摘要与带 mid 行数不一致")
                self._verify_search_text(entry["search_text"], published_raw)
                return rows
            except CacheStoreError:
                raise
            except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise CacheStoreError(f"缓存行读取失败({path}): {exc}") from exc

    @staticmethod
    def _digest_value(value: Any) -> str:
        return _digest_value(value)

    def load_entry(self, path: str) -> dict[str, Any] | None:
        """单个条目的全部内容(含行、待定行、引用、消息 ID); 不存在返回 None。"""
        columns = ", ".join(_FILE_COLUMNS)
        row_columns = ", ".join(_ROW_COLUMNS)
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                row = self._conn.execute(
                    f"SELECT {columns} FROM files WHERE path = ?", (path,)
                ).fetchone()
                if row is None:
                    return None
                entry = self._decode(row)
                if entry["deleted"]:
                    return None
                self._verify_files_digest(entry, row)
                file_id = entry["id"]
                cursor = self._conn.execute(
                    f"SELECT {row_columns} FROM cache_rows WHERE file = ? ORDER BY ord",
                    (file_id,),
                )
                raw_rows: list[list] = []
                published: list[list] = []
                pending: list[list] = []
                references: list[list] = []
                for item in cursor:
                    self._validate_row(item, require_ord=False)
                    raw_rows.append(list(item))
                    fields = [item[2], item[3], item[4], item[5], item[6], item[7],
                              item[8], item[9], item[10], item[0]]
                    (published if item[1] is not None else pending).append(fields)
                    if item[11] is not None:
                        references.append([
                            item[0],
                            self._load_json(item[11], "ats", list),
                            self._load_json(item[12], "replies", list),
                        ])
                sorted_raw = _sort_raw_rows(raw_rows)
                published_raw = [raw for raw in sorted_raw if raw[1] is not None]
                if self._digest_value(published_raw) != entry["published_digest"]:
                    raise CacheStoreError("缓存已发布行摘要校验失败")
                by_bot: dict[str, list[str]] = {}
                bot_pairs: list[list[str]] = []
                for mid, bot in self._conn.execute(
                    "SELECT mid, bot FROM bot_mids WHERE file = ? ORDER BY mid, bot",
                    (file_id,),
                ):
                    if not isinstance(mid, str) or not isinstance(bot, str):
                        raise CacheStoreError("缓存 bot_mids 条目非法")
                    by_bot.setdefault(bot, []).append(mid)
                    bot_pairs.append([mid, bot])
                bots_digest = _digest_value([sorted_raw, bot_pairs])
                if bots_digest != entry["rows_digest"]:
                    raise CacheStoreError("缓存全量行摘要校验失败")
                summary = entry["summary"]
                if summary["row_count"] != len(published):
                    raise CacheStoreError("缓存摘要与已发布行数不一致")
                if summary["rows_with_mid"] != sum(1 for fields in published if fields[1]):
                    raise CacheStoreError("缓存摘要与带 mid 行数不一致")
                self._verify_search_text(entry["search_text"], published_raw)
            except CacheStoreError:
                raise
            except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise CacheStoreError(f"缓存条目读取失败({path}): {exc}") from exc
        entry["rows"] = published
        entry["pending_rows"] = pending
        entry["references"] = references
        entry["bot_mids_by_bot"] = {b: m for b, m in by_bot.items() if b}
        entry["bot_mids"] = [m for b, m in by_bot.items() for m in m]
        return entry

    # ── 写 ───────────────────────────────────────────────────

    def max_revision(self) -> int:
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) FROM files"
                ).fetchone()
                return int(row[0]) if row else 0
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存版本号读取失败: {exc}") from exc

    def write_entries(self, entries: list[dict[str, Any]]) -> None:
        """整体替换给定条目; 旧 revision 不会覆盖更新的条目。"""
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
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                with self._conn as conn:
                    for entry in entries:
                        path = entry["path"]
                        revision = int(entry.get("revision") or 0)
                        existing = conn.execute(
                            "SELECT id, revision FROM files WHERE path = ?", (path,)
                        ).fetchone()
                        if existing is not None and revision < int(existing[1]):
                            continue  # stale background snapshot
                        file_id = int(existing[0]) if existing is not None else None
                        targets = {item[0]: item for item in entry.get("references") or []}
                        raw_rows = [
                            list(values)
                            for values in self._row_values(entry, targets)
                        ]
                        sorted_raw = _sort_raw_rows(raw_rows)
                        published_raw = [
                            raw for raw in sorted_raw if raw[1] is not None
                        ]
                        bot_pairs = sorted({
                            (str(mid), str(bot))
                            for mid, bot in self._mid_values(entry)
                        })
                        base_fields = self._file_db_fields(entry)
                        files_digest = self._files_digest_from_fields(base_fields)
                        base_fields["deleted"] = 0
                        base_fields["files_digest"] = files_digest
                        base_fields["published_digest"] = _digest_value(published_raw)
                        base_fields["rows_digest"] = _digest_value(
                            [sorted_raw, bot_pairs]
                        )
                        values = tuple(base_fields[column] for column in _VALUE_COLUMNS)
                        conn.execute(file_sql, (file_id, path) + values)
                        if file_id is None:
                            file_id = self._file_id(conn, path)
                        conn.execute("DELETE FROM cache_rows WHERE file = ?", (file_id,))
                        conn.execute("DELETE FROM bot_mids WHERE file = ?", (file_id,))
                        conn.executemany(
                            row_sql,
                            ([file_id] + raw for raw in sorted_raw),
                        )
                        conn.executemany(
                            "INSERT OR IGNORE INTO bot_mids (file, mid, bot) VALUES (?, ?, ?)",
                            ([file_id, mid, bot] for mid, bot in bot_pairs),
                        )
            except CacheStoreError:
                raise
            except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                raise CacheStoreError(f"缓存条目写入失败: {exc}") from exc

    @staticmethod
    def _file_db_fields(entry: dict[str, Any]) -> dict[str, Any]:
        summary = entry["summary"]
        mid_ids = entry.get("mid_ids") or b""
        if isinstance(mid_ids, (bytearray, memoryview)):
            mid_ids = bytes(mid_ids)
        bots = entry.get("bots") or []
        bot_self_ids = entry.get("bot_self_ids") or {}
        return {
            "path": entry["path"],
            "mtime": float(entry["mtime"]),
            "mtime_ns": entry["mtime_ns"],
            "ctime_ns": entry["ctime_ns"],
            "change_ns": entry["change_ns"],
            "size": entry["size"],
            "offset": entry["offset"],
            "inode": entry["inode"],
            "tail_anchor": bytes(entry.get("tail_anchor") or b""),
            "head_anchor": bytes(entry.get("head_anchor") or b""),
            "prefix_digest": entry.get("prefix_digest") or "",
            "bots": json.dumps(bots, ensure_ascii=False),
            "bot_self_ids": json.dumps(bot_self_ids, ensure_ascii=False),
            "summary": json.dumps(summary, ensure_ascii=False, sort_keys=True),
            "mid_ids": mid_ids,
            "search_text": str(entry.get("search_text") or ""),
            "revision": int(entry.get("revision") or 0),
            "config_digest": str(entry.get("config_digest") or ""),
        }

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

    def delete_entries(
        self, paths: list[str], *, revision: int | None = None,
    ) -> None:
        if not paths:
            return
        with self._lock:
            if self._conn is None:
                raise CacheStoreError("缓存库未打开")
            try:
                with self._conn as conn:
                    for path in paths:
                        existing = conn.execute(
                            "SELECT id, revision FROM files WHERE path = ?", (path,)
                        ).fetchone()
                        if existing is None:
                            continue
                        file_id = int(existing[0])
                        conn.execute(
                            "DELETE FROM cache_rows WHERE file = ?", (file_id,)
                        )
                        conn.execute(
                            "DELETE FROM bot_mids WHERE file = ?", (file_id,)
                        )
                        if revision is None:
                            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
                        else:
                            new_revision = max(int(revision), int(existing[1]))
                            conn.execute(
                                "UPDATE files SET deleted = 1, revision = ? WHERE id = ?",
                                (new_revision, file_id),
                            )
            except sqlite3.Error as exc:
                raise CacheStoreError(f"缓存条目删除失败: {exc}") from exc

    def discard(self) -> None:
        """关闭连接并删除缓存文件; 供内容损坏时整库作废重建。"""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
            self._discard_file()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
