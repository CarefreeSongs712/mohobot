"""mohobot 数据加载(只读) — data/history 为唯一数据源。

对 mohobot 的 data/ 目录只读:
  history/group/{群号}.jsonl                          群聊合并归档(跨 bot 去重,
                                                      行内 bot_id 标注归属)
  history/{bot_id}/private/{chat_id}.jsonl            私聊事件流(按 bot 分目录)
  cache/image_cache_map.json                         VLM 图片概括缓存
  bots/{bot_id}/config.json                          bot 昵称与 QQ

history JSONL 每行一个事件, 只增不删:
  post_type="message"       收到的消息(群里所有成员的消息都在)
  post_type="message_sent"  bot 自己发送的消息(WSServer 出站层归档)

审核范围(面板侧过滤, 归档保持完整):
  - 私聊: 全部消息(按 bot 独立会话)
  - 群聊(单文件会话, key 的 bot 段固定为 "_merged"):
    只留 bot 的发言(message_sent, bot 取行内 bot_id)与用户 @ 某只 bot
    或引用某只 bot 发言的消息(命中归属到该 bot)。
    引用过滤需要每只 bot 的发言 mid 集合(bot_mids_by_bot)与 self_id,
    解析时随行构建。

身份: 优先 message_id("mid:<id>", history 只增不删 → 审核结论永不失联);
无 message_id 时退回内容指纹(sha256(session_key|kind|time|content))。

性能与内存(issue #236):
  - 每个文件增量解析(记录上次读取 offset, 只解析新增字节), mtime/size
    失效; 群聊过滤在解析时按行判定(bot message_id 集合随解析同步构建,
    引用消息必然晚于被引用的 bot 发言入档)。
  - 每个文件分两层: 常驻的「摘要」(标量元数据: 元信息、入审总数、最后时间、
    显示名、唯一身份计数; 搜索全文持久化只落 SQLite, 身份集合仅随热行临时构建)
    与按需加载的「行」(解析行、消息 ID、引用索引)。会话列表 / 分类计数
    用标量摘要与 SQLite 身份表(无缓存时按需加载行后立即释放); 搜索从
    SQLite search_text 预筛后按需读取候选行; 行仅在需要时加载, 超过预算
    按最近最少使用淘汰, 单文件超过预算也在用完后卸载。常驻内存不随
    history 行数增长。
  - 行按文件持久化到 SQLite 缓存(review/data/loader_cache.db, 传
    cache_path 才启用): 冷启动只读摘要, 落盘只重写有增量的文件; 没有可用
    缓存时冷解析全量 history(生产 1.2GB/219 万行, 会把面板卡住几分钟)。
  - 加载器方法为同步纯函数, 由调用方(run_in_executor)决定执行线程;
    内部用线程锁保护缓存, 允许并发调用。
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import threading
import time
import uuid
from array import array
from collections import Counter
from pathlib import Path
from typing import Any

from mohobot.utils.cq_code import message_segments
from review.cache_store import CacheStoreError, LoaderCacheStore

SCAN_TTL = 5.0  # 会话列表扫描的短 TTL(秒)

# 群聊合并会话的 bot 段固定值(session_key = "_merged/group/{群号}")
MERGED_BOT_ID = "_merged"

_ROW_FIELDS = ("kind", "mid", "uid", "nick", "text", "image_url", "time", "bot",
               "source", "_position")


def _as_anchor(value: Any) -> bytes:
    """缓存里的头/尾锚点 → bytes(兼容旧 sidecar 的 latin-1 字符串)。"""
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, str):
        try:
            return value.encode("latin-1")
        except UnicodeEncodeError:
            return b""
    return b""


def _mid_int(mid: str) -> int | None:
    """规范十进制且落在 int64 内的 message_id → int; 其它形式返回 None。"""
    if not mid or not mid.isascii() or not mid.lstrip("-").isdigit():
        return None
    value = int(mid)
    if str(value) != mid or not -(1 << 63) <= value < (1 << 63):
        return None
    return value


def session_key(bot_id: str, chat_type: str, chat_id: str) -> str:
    return f"{bot_id}/{chat_type}/{chat_id}"


class InvalidSessionKey(ValueError):
    """Invalid session input or a history path outside its data boundary."""


def parse_session_key(key: str) -> tuple[str, str, str]:
    parts = key.split("/") if isinstance(key, str) else []
    if (len(parts) != 3 or any(
        not part or part in (".", "..")
        or any(not (char.isalnum() or char in "_-.") for char in part)
        for part in parts
    )):
        raise InvalidSessionKey("bad session key")
    bot_id, chat_type, chat_id = parts
    if chat_type not in ("private", "group") or (
        bot_id == MERGED_BOT_ID and chat_type != "group"
    ):
        raise InvalidSessionKey("bad session key")
    return bot_id, chat_type, chat_id


def content_fingerprint(sk: str, kind: str, timestamp: Any, content: str) -> str:
    """无 message_id 时的兜底身份(内容指纹)。"""
    raw = f"{sk}|{kind}|{timestamp}|{content}"
    return "hash:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def entry_identity(mid: str, fallback: str) -> str:
    """审核条目身份: message_id 优先。"""
    return f"mid:{mid}" if mid else fallback


def user_id_of_role(role: str) -> str:
    """从 "1070813311-次瓦音匀" 提取 QQ 号; 非该形态返回空。"""
    if not role or role in ("user", "assistant", "bot", "summary", "system"):
        return ""
    head = role.split("-", 1)[0].strip()
    return head if head.isdigit() else ""


def format_ts(ts: Any) -> str:
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return ""
    if t <= 0:
        return ""
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(t, tz).strftime("%Y-%m-%d %H:%M:%S")


# 非文本段的展示占位
_SEG_PLACEHOLDERS = {
    "record": "[语音]",
    "video": "[视频]",
    "face": "[表情]",
    "forward": "[合并转发]",
    "json": "[卡片消息]",
    "file": "[文件]",
}

# Windows NTFS ChangeTime 查询(issue #133): st_ctime 在 Windows 上是创建时间,
# 保持 mtime 的等长就地重写没有任何 stat 信号; ChangeTime 在数据写入与元数据
# 修改时更新且不会因 os.utime 恢复 mtime 而回退, 可作为文件身份的一项。
# 非 Windows 平台返回 -1, 同样的职责由 POSIX st_ctime_ns 承担。
if os.name == "nt":
    try:
        import ctypes
        from ctypes import wintypes

        class _FileBasicInfo(ctypes.Structure):
            _fields_ = [
                ("CreationTime", ctypes.c_longlong),
                ("LastAccessTime", ctypes.c_longlong),
                ("LastWriteTime", ctypes.c_longlong),
                ("ChangeTime", ctypes.c_longlong),
                ("FileAttributes", wintypes.DWORD),
                ("_pad", wintypes.DWORD),
            ]

        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _k32.CreateFileW.restype = wintypes.HANDLE
        _k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        _GetFileInformationByHandleEx = _k32.GetFileInformationByHandleEx
        _GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        _GetFileInformationByHandleEx.restype = wintypes.BOOL
        _k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32.CloseHandle.restype = wintypes.BOOL
        _WIN_CHANGE_TIME_OK = True
    except Exception:  # pragma: no cover - 受限环境无法加载 kernel32
        _WIN_CHANGE_TIME_OK = False
else:
    _WIN_CHANGE_TIME_OK = False


def _file_change_time_ns(path: str | Path) -> int:
    """文件的变更时间(ns 级); 非 Windows 或查询失败返回 -1。

    Windows 上返回 NTFS ChangeTime(100ns ticks since 1601); 该值在写入
    内容或修改元数据时变化, 用于发现"等长就地重写 + 恢复 mtime"这种没有
    其它 stat 信号的非追加更新(issue #133)。
    """
    if not _WIN_CHANGE_TIME_OK:
        return -1
    handle = _k32.CreateFileW(str(path), 0, 0x7, None, 3, 0x80, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        return -1
    try:
        info = _FileBasicInfo()
        ok = _GetFileInformationByHandleEx(
            handle, 0, ctypes.byref(info), ctypes.sizeof(info),
        )
        return int(info.ChangeTime) if ok else -1
    except Exception:
        return -1
    finally:
        _k32.CloseHandle(handle)


def _render_message(message: Any) -> tuple[str, str]:
    """把消息段渲染为 (展示文本, 第一张照片 url)。

    - 文本段拼接; 图片段: NapCat summary(如 "[动画表情]")直接用,
      照片用 "[图片]" 占位并返回第一张照片的 url(供展示 + VLM 概括);
    - at/reply 段不进内容(它们只表达"对谁说/引用谁");
    - 其它段走占位表; 不把段列表 repr 或 base64 塞进内容。
    """
    # 与运行时共用单层 CQ 解码；转义的 CQ 文本不能变成控制段。
    message = message_segments(message)
    text = ""
    markers: list[str] = []
    image_url = ""
    for seg in message:
        if not isinstance(seg, dict):
            continue
        stype = seg.get("type")
        data = seg.get("data") or {}
        if stype == "text":
            text += str(data.get("text", "") or "")
        elif stype in ("at", "reply"):
            continue
        elif stype == "image":
            summary = str(data.get("summary", "") or "").strip()
            if summary:
                markers.append(summary if summary.startswith("[") else f"[{summary}]")
            else:
                markers.append("[图片]")
                if not image_url:
                    image_url = str(data.get("url", "") or "")
        else:
            markers.append(_SEG_PLACEHOLDERS.get(stype, "[消息]"))
    body = " ".join(m for m in markers if m)
    combined = (text + (" " + body if body else "")).strip()
    return (combined, image_url)


class _FileIndex:
    """单个 history JSONL 的增量解析缓存。"""

    __slots__ = ("mtime", "mtime_ns", "ctime_ns", "change_ns", "generation",
                 "tail_anchor", "head_anchor", "verified_identity", "size",
                 "offset", "inode", "prefix_digest", "prefix_hasher",
                 "rows", "bot_mids", "seen_mids", "mid_positions", "row_slots",
                 "bot_mids_by_bot", "bot_self_ids", "bots",
                 "reference_rows", "reference_targets", "reference_lookup",
                 "pending_references",
                 # 冷/热两层(见 MohobotData): 冷索引只保留元数据与摘要
                 "loaded", "last_touch",
                 "row_count", "rows_with_mid", "nomid_count", "dup_keys", "last_ts",
                 "display_name", "mid_ids", "mid_others", "nomid_fps",
                 "nomid_keys", "exempt_counts", "search_text",
                 "cache_base_revision", "cache_local_version",
                 # 本次解析新增/替换的行: 摘要只处理它们, 不扫描其余行(#186)
                 "_added", "_removed", "_rebuilt", "_summary_valid")

    def __init__(self) -> None:
        # 行是否在内存: 冷索引(False)只有元数据与摘要, 行按需加载
        self.loaded: bool = False
        self.last_touch: int = 0
        # 摘要: 解析后由 MohobotData._refresh_summary 维护, 供不触碰行的入口使用
        self.row_count: int = 0
        self.rows_with_mid: int = 0      # 带 message_id 的已发布行(每行身份唯一)
        self.nomid_count: int = 0        # 无 message_id 的唯一身份数(冷摘要只存这个标量)
        self.dup_keys: int = 0           # 群合并: 无 mid 用户行里被兜底去重掉的行数
        self.last_ts: int = 0
        self.display_name: str = ""
        self.mid_ids = array("q")           # 已接受行的数值型 message_id(有序)
        self.mid_others: frozenset[str] = frozenset()   # 非数值型 message_id
        self.nomid_fps: frozenset[str] = frozenset()    # 无 message_id 行的内容指纹身份
        self.nomid_keys: Counter = Counter()            # 群合并: 无 mid 用户行的 (time, uid, text_hash) → 行数
        self.exempt_counts: dict[str, int] = {}         # 管理员免检行: 身份 → 行数
        self.search_text: str = ""          # 兼容占位; 搜索全文只存 SQLite, 不常驻
        self.cache_base_revision: int = 0   # 最近加载/已知的数据库 revision(CAS 基线)
        self.cache_local_version: int = 0   # 本 writer 的本地单调写入版本
        self._added: list[dict[str, Any]] = []
        self._removed: list[dict[str, Any]] = []
        self._rebuilt = False    # reset(): 行整体作废, 摘要必须全量重建
        self._summary_valid = False
        self.mtime: float = -1.0
        # 高精度文件身份(issue #133): float mtime 在部分文件系统上精度不足,
        # 等长替换/就地重写可能保持 (mtime, size) 不变。identity() 同时纳入
        # mtime_ns/size/inode/ctime_ns, 派生缓存一律按 identity 失效。
        self.mtime_ns: int = -1
        self.ctime_ns: int = -1
        # Windows NTFS ChangeTime(其它平台 -1): 发现保持 mtime 的就地改写。
        self.change_ns: int = -1
        # 内容代次: 每次实际解析(追加/重读)自增, 供派生缓存做二级失效。
        self.generation: int = 0
        # 已消费前缀的完整摘要: 增长时必须逐块校验, 首尾采样不能证明纯追加。
        # hasher 仅驻内存; 缓存库保存 digest, 重启后校验时重建 hasher。
        self.prefix_hasher: Any = hashlib.sha256()
        self.prefix_digest: str = self.prefix_hasher.hexdigest()
        # 首尾锚点只用于同身份下的轻量兜底, 不作为纯追加证明。
        self.tail_anchor: bytes = b""
        # 头/尾锚点最近一次复核通过时的文件身份(issue #136 review N4):
        # 身份完全一致时复用复核结论, 避免每次读索引都重新打开文件 seek;
        # 大文件另行跳过锚点(见 MohobotData._ANCHOR_VERIFY_MAX_BYTES)。
        self.verified_identity: tuple[int, int, int, int, int] | None = None
        # 头/尾锚点各只覆盖 _TAIL_ANCHOR_BYTES(64) 字节: 文件身份(含
        # ChangeTime/ctime)不变时用它复核首尾内容; 落在两者之间的"中段
        # 等长改写"发现不了, 需依赖 change_ns/ctime 的推进(见 identity())。
        self.head_anchor: bytes = b""
        self.size: int = -1
        # 文件身份(inode): 等长替换 + 保守 mtime 时仅靠 (mtime,size) 无法发现,
        # 会继续复用旧解析结果导致漏审(issue #8 第 2 点)。
        self.inode: int = 0
        self.offset: int = 0
        # 过滤后的行(仅入审内容): {kind, mid, uid, nick, text, image_url, time, bot}
        # 同一 message_id 重复推送(断线重推/好友请求重发)在解析时去重, 只留首条
        self.rows: list[dict[str, Any]] = []
        # 该会话内 bot 发言的 message_id 集合(引用过滤用; 含未过过滤的转发)
        self.bot_mids: set[str] = set()
        # 已见 message_id(去重用; 与 rows 同生命周期)
        self.seen_mids: set[str] = set()
        # Accepted identities -> archive positions -> list slots. Late candidates
        # may replace a later copy; owner-only updates need no history scan.
        self.mid_positions: dict[str, int] = {}
        self.row_slots: dict[int, int] = {}
        # 群合并文件专用: {bot_id: 该 bot 发言的 mid 集合}(引用过滤按 bot 归属判定)
        self.bot_mids_by_bot: dict[str, set[str]] = {}
        # 群合并文件专用: {bot_id: self_id(QQ)}(来自 message_sent 行, @ 过滤兜底)
        self.bot_self_ids: dict[str, str] = {}
        # 群合并文件专用: 出现过的 bot_id(会话列表的 bots 字段)
        self.bots: list[str] = []
        # Keep rendered candidates and reference IDs, never raw message segments.
        # A reverse index limits late-echo work to rows mentioning that identity.
        self.reference_rows: dict[int, dict[str, Any]] = {}
        self.reference_targets: dict[int, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self.reference_lookup: dict[tuple[str, str], set[int]] = {}
        self.pending_references: set[int] = set()

    # ── 缓存条目(行按 _ROW_FIELDS 存成紧凑列表) ────────────────

    @classmethod
    def from_cache(cls, d: dict[str, Any]) -> "_FileIndex":
        idx = cls()
        idx.restore(d)
        return idx

    def _restore_meta(self, d: dict[str, Any]) -> None:
        self.mtime = float(d.get("mtime") or 0)
        self.size = int(d.get("size") or 0)
        self.offset = int(d.get("offset") or 0)
        self.inode = int(d.get("inode") or 0)
        self.bot_self_ids = {
            str(k): str(v) for k, v in (d.get("bot_self_ids") or {}).items()
        }
        self.bots = [str(x) for x in (d.get("bots") or [])]
        self.mtime_ns = int(d.get("mtime_ns") or -1)
        self.ctime_ns = int(d.get("ctime_ns") or -1)
        self.change_ns = int(d.get("change_ns") or -1)
        self.prefix_digest = str(d.get("prefix_digest") or "")
        self.prefix_hasher = None
        self.tail_anchor = _as_anchor(d.get("tail_anchor"))
        self.head_anchor = _as_anchor(d.get("head_anchor"))
        self.verified_identity = None

    def restore(self, d: dict[str, Any]) -> None:
        """把含行的缓存条目填入本索引(冷 → 热); 摘要随后由解析器按行重建。"""
        self._restore_meta(d)
        self.cache_base_revision = int(d.get("revision") or 0)
        self.cache_local_version = 0
        self.bot_mids = {str(x) for x in (d.get("bot_mids") or [])}
        self.bot_mids_by_bot = {
            str(k): {str(x) for x in (v or [])}
            for k, v in (d.get("bot_mids_by_bot") or {}).items()
        }
        self.rows = [dict(zip(_ROW_FIELDS, r)) for r in (d.get("rows") or [])]
        self.reindex_rows()
        rows = {r["_position"]: r for r in self.rows}
        pending = [dict(zip(_ROW_FIELDS, r)) for r in d.get("pending_rows", [])]
        rows.update((r["_position"], r) for r in pending)
        pending_positions = {r["_position"] for r in pending}
        for position, ats, replies in d.get("references", []):
            if position in rows:
                self.track_reference(rows[position], tuple(ats), tuple(replies),
                                     pending=position in pending_positions)
        self.search_text = ""
        self._summary_valid = False  # 摘要由解析器按恢复出来的行重建
        self.loaded = True

    def apply_summary(self, d: dict[str, Any]) -> None:
        """只填元数据与摘要(冷启动的常驻状态, 不含行)。"""
        self._restore_meta(d)
        self.cache_base_revision = int(d.get("revision") or 0)
        self.cache_local_version = 0
        summary = d.get("summary") or {}
        self.row_count = int(summary.get("row_count") or 0)
        self.rows_with_mid = int(summary.get("rows_with_mid") or 0)
        self.nomid_count = int(summary.get("nomid_count") or 0)
        self.dup_keys = int(summary.get("dup_keys") or 0)
        self.last_ts = int(summary.get("last_ts") or 0)
        self.display_name = str(summary.get("display_name") or "")
        self.mid_ids = array("q")
        self.mid_others = frozenset()
        self.nomid_fps = frozenset()
        self.nomid_keys = Counter()
        self.exempt_counts = {}
        self.search_text = ""
        self.loaded = False

    def to_cache(self, path: str) -> dict[str, Any]:
        """含行的缓存条目(与 restore 同构); 行字段复制成新列表, 快照不可变。"""
        rows = list(self.rows)
        return {
            "path": path,
            "mtime": self.mtime, "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns, "change_ns": self.change_ns,
            "size": self.size, "offset": self.offset, "inode": self.inode,
            "tail_anchor": self.tail_anchor, "head_anchor": self.head_anchor,
            "prefix_digest": self.prefix_digest,
            "bots": list(self.bots), "bot_self_ids": dict(self.bot_self_ids),
            "summary": {
                "row_count": self.row_count, "rows_with_mid": self.rows_with_mid,
                "nomid_count": self.nomid_count,
                "dup_keys": self.dup_keys, "last_ts": self.last_ts,
                "display_name": self.display_name,
            },
            "mid_ids": b"",
            "search_text": "\n".join(r["text"].lower() for r in rows),
            "revision": self.cache_base_revision,
            "bot_mids": sorted(self.bot_mids),
            "bot_mids_by_bot": {
                k: sorted(v) for k, v in self.bot_mids_by_bot.items()
            },
            "rows": [[r[f] for f in _ROW_FIELDS] for r in rows],
            "pending_rows": [
                [self.reference_rows[pos][f] for f in _ROW_FIELDS]
                for pos in sorted(self.pending_references)
            ],
            "references": [
                [pos, list(ats), list(replies)]
                for pos, (ats, replies) in self.reference_targets.items()
            ],
        }

    def has_identity(self, identity: str) -> bool:
        """该审核身份是否属于本文件已接受的行(message_id 优先, 否则内容指纹)。"""
        if not identity.startswith("mid:"):
            return identity in self.nomid_fps
        mid = identity[4:]
        value = _mid_int(mid)
        if value is None:
            return mid in self.mid_others
        at = bisect.bisect_left(self.mid_ids, value)
        return at < len(self.mid_ids) and self.mid_ids[at] == value

    def distinct_total(self) -> int:
        """按审核身份去重后的入审条数(与逐行去重的结果一致)。"""
        return self.rows_with_mid + self.nomid_count

    def session_total(self, merged: bool) -> int:
        """会话列表的入审总数: 群合并会话用兜底去重后的数量, 其余用行数。"""
        return self.row_count - self.dup_keys if merged else self.row_count

    def unload(self) -> None:
        """释放行与解析索引, 回到冷状态; 元数据与摘要保留, 行下次按需加载。"""
        self.rows = []
        self.bot_mids = set()
        self.seen_mids = set()
        self.mid_positions = {}
        self.row_slots = {}
        self.bot_mids_by_bot = {}
        self.reference_rows = {}
        self.reference_targets = {}
        self.reference_lookup = {}
        self.pending_references = set()
        self.prefix_hasher = None
        self._added = []
        self._removed = []
        self.mid_ids = array("q")
        self.mid_others = frozenset()
        self.nomid_fps = frozenset()
        self.nomid_keys = Counter()
        self.exempt_counts = {}
        self.loaded = False

    def reindex_rows(self) -> None:
        self.row_slots = {row["_position"]: slot for slot, row in enumerate(self.rows)}
        self.mid_positions = {row["mid"]: row["_position"] for row in self.rows if row["mid"]}
        self.seen_mids = set(self.mid_positions)

    def accept_row(self, row: dict[str, Any]) -> bool:
        """Keep the earliest currently valid archive position for each mid."""
        position, mid = row["_position"], row["mid"]
        previous = self.mid_positions.get(mid) if mid else None
        if previous is not None:
            if previous < position:
                self.discard_reference(position)
                return False
            slot = self.row_slots.pop(previous)
            if previous != position:
                self.discard_reference(previous)
        else:
            slot = self.row_slots.get(position)
        if slot is None:
            slot = len(self.rows)
            self.rows.append(row)
        else:
            self._removed.append(self.rows[slot])
            self.rows[slot] = row
        self._added.append(row)
        self.row_slots[position] = slot
        if mid:
            self.mid_positions[mid] = position
            self.seen_mids.add(mid)
        if position in self.reference_rows:
            self.reference_rows[position] = row
            self.pending_references.discard(position)
        return True

    def track_reference(self, row, ats, replies, *, pending: bool) -> None:
        position = row["_position"]
        previous = self.mid_positions.get(row["mid"]) if row["mid"] else None
        if previous is not None and previous < position:
            return
        ats, replies = tuple(dict.fromkeys(ats)), tuple(dict.fromkeys(replies))
        self.reference_rows[position] = row
        self.reference_targets[position] = (ats, replies)
        for kind, values in (("at", ats), ("reply", replies)):
            for value in values:
                self.reference_lookup.setdefault((kind, value), set()).add(position)
        if pending:
            self.pending_references.add(position)

    def discard_reference(self, position: int) -> None:
        ats, replies = self.reference_targets.pop(position, ((), ()))
        for kind, values in (("at", ats), ("reply", replies)):
            for value in values:
                key = (kind, value)
                positions = self.reference_lookup[key]
                positions.discard(position)
                if not positions:
                    self.reference_lookup.pop(key)
        self.reference_rows.pop(position, None)
        self.pending_references.discard(position)

    def identity(self) -> tuple[int, int, int, int, int]:
        """文件身份: (mtime_ns, size, inode, ctime_ns, change_ns)。

        任一项变化 → 派生缓存必须失效(issue #133)。ctime 在 POSIX 上随
        inode 元数据变化; Windows 的 st_ctime 是创建时间, 改由 NTFS
        ChangeTime(change_ns) 发现"保持 mtime 的等长就地重写"。头/尾锚点
        只覆盖首尾各 64B, 仅作为首尾内容微改的兜底, 不覆盖中段等长改写
        (需靠 change_ns/ctime 推进发现)。
        """
        return (self.mtime_ns, self.size, self.inode, self.ctime_ns,
                self.change_ns)

    def reset(self) -> None:
        """丢弃已解析行, 回到全量重读状态(文件被截断/替换/改写)。"""
        self.rows = []
        self.bot_mids = set()
        self.seen_mids = set()
        self.mid_positions.clear()
        self.row_slots.clear()
        self.bot_mids_by_bot = {}
        self.bot_self_ids = {}
        self.bots = []
        self.reference_rows.clear()
        self.reference_targets.clear()
        self.reference_lookup.clear()
        self.pending_references.clear()
        self._added = []
        self._removed = []
        self._rebuilt = True        # 行整体作废: 摘要必须全量重建
        self._summary_valid = False
        self.mid_ids = array("q")
        self.mid_others = frozenset()
        self.nomid_fps = frozenset()
        self.nomid_keys = Counter()
        self.exempt_counts = {}
        self.offset = 0
        self.prefix_hasher = hashlib.sha256()
        self.prefix_digest = self.prefix_hasher.hexdigest()
        self.tail_anchor = b""
        self.head_anchor = b""
        self.verified_identity = None
        self.generation += 1


class MohobotData:
    """只读访问 mohobot 数据目录(history 增量解析 + mtime 失效缓存)。

    方法均为同步纯函数; 内部线程锁保护, 允许调用方用线程池并发执行。
    cache_path 传入时启用按文件的 SQLite 持久化(重启免冷解析)。

    内存模型(issue #236): 冷摘要只有标量元数据(不含搜索全文、身份集合或
    去重键集合); 行与身份集合随热索引加载、受预算约束并在淘汰时释放; 预算
    约束入口返回后的常驻索引, 单次全量解析/返回整会话列表的瞬时峰值仍随该
    文件或会话大小增长, 超过 _HOT_ROW_BUDGET 行或 _HOT_FILE_BUDGET 个文件后淘汰最近最少
    使用的一个, 单文件自身超过行预算时也在每次入口用完即卸载。淘汰前该
    文件的增量必然已落盘(没有缓存库时下次重新解析 history), 所以"行不在
    内存"不等于解析结果丢失。
    """

    # 行(含待定引用行)与热文件数的常驻上限(入口返回后; 单次全量解析/返回整会话
    # 列表的瞬时峰值随该文件或会话大小增长, 不在此预算内)
    _HOT_ROW_BUDGET = 120_000
    _HOT_FILE_BUDGET = 16
    # 缓存格式版本见 cache_store.SCHEMA_VERSION。v13 及以前的单文件 JSON
    # sidecar 不是 SQLite 库, 打开时自动作废并冷解析, 无需手工迁移。
    _PREFIX_READ_CHUNK = 1 << 20  # 增长时流式校验前缀, 不复制整个旧文件
    _SAVE_MIN_INTERVAL = 30.0  # 缓存保存节流(秒)
    _TAIL_ANCHOR_BYTES = 64    # 已消费字节的尾部锚点长度(非追加更新探测)
    # 超过该大小的文件不再做锚点内容复核(issue #136 review N4): 大归档每次
    # 请求都多一次 open+seek, 而元数据(ChangeTime/ctime)已覆盖真实写入路径;
    # 该兜底只针对"同 tick 内等长改写", 对 1MB+ 文件收益不成比例。
    _ANCHOR_VERIFY_MAX_BYTES = 1 << 20

    def __init__(self, data_dir: str | Path, cache_path: str | Path | None = None,
                 exempt_uids=None):
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        # 管理员免检: 这些 QQ 发出的用户消息不计入待审(enrich 时标 exempt),
        # 已被判定(normal/abnormal)的结论不受影响; LLM 回复照常审。
        self._exempt_uids = {str(u) for u in (exempt_uids or [])}
        self._config_digest = hashlib.sha256(
            "\n".join(sorted(self._exempt_uids)).encode("utf-8")
        ).hexdigest()
        self._writer_id = uuid.uuid4().hex
        self._next_local_version = 0
        self._tombstone_revisions: dict[str, int] = {}
        self._init_lock = threading.Lock()
        self._writing: Counter = Counter()  # 正在提交但尚未确认的缓存路径
        self._file_cache: dict[str, _FileIndex] = {}     # path -> _FileIndex
        self._meta_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._imgmap_cache: tuple[float, dict] | None = None
        self._scan_cache: tuple[float, list[dict]] | None = None
        # 按文件持久化缓存(可选): 首次使用时打开, 只载入元数据与摘要
        self._cache_path = Path(cache_path) if cache_path else None
        self._cache_loaded = False
        self._store: LoaderCacheStore | None = None
        self._last_save = 0.0
        self._dirty: set[str] = set()      # 有增量且尚未落盘的文件(绝对路径)
        self._saving = False
        self._save_thread: threading.Thread | None = None
        self._tick = 0                     # 热索引的最近使用序号(淘汰依据)
        # 群聊合并行缓存: group_id -> ((文件, 身份, 代次), 排序去重后的行)
        # 身份包含 inode/ctime(issue #133), 等长替换也能让缓存失效。
        self._merged_cache: dict[str, tuple[tuple, list[dict[str, Any]]]] = {}
        # Classification cache: file generations + statuses + store revision ->
        # {session_key: (normal, abnormal, unreviewed)}; one pass per snapshot.
        self._pending_cache: tuple[tuple, dict[str, tuple[int, int, int]]] | None = None

    @property
    def exempt_uids(self) -> set[str]:
        """免检 QQ 集合(管理员名单, 只读副本)。"""
        return set(self._exempt_uids)

    # ── 缓存库: 载入摘要 / 行按需恢复 / 淘汰 ──────────────────

    def _ensure_cache_loaded(self) -> None:
        """首次使用时打开缓存库, 只载入各文件的元数据与摘要(不含行)。

        单飞初始化: 其他请求等待缓存就绪后再解析/标脏, 避免初始化窗口内
        漏记 dirty。缓存库不可用或内容损坏时整库作废并从 history 冷解析重建。
        """
        if self._cache_loaded:
            return
        with self._init_lock:
            if self._cache_loaded:
                return
            if self._cache_path is None:
                self._cache_loaded = True
                return
            store = LoaderCacheStore(self._cache_path)
            entries: dict[str, dict[str, Any]] | None = None
            tombstones: dict[str, int] = {}
            for _attempt in range(2):
                entries = None
                tombstones = {}
                try:
                    store.open()
                    with store.read_snapshot():
                        loaded_entries = store.load_files()
                        loaded_tombstones = store.load_tombstones()
                        store.max_revision()  # 校验 meta 全局 revision 计数器
                    entries = loaded_entries
                    tombstones = loaded_tombstones
                    break
                except (CacheStoreError, ValueError, TypeError, KeyError):
                    # 头部/版本/表结构、摘要或墓碑损坏: 关闭整库后重试一次。
                    store.discard()
                    store = LoaderCacheStore(self._cache_path)
            if entries is None:
                store.close()
                self._cache_loaded = True
                return
            rejected: list[str] = []
            for rel, entry in entries.items():
                try:
                    path = self._restored_history_path(rel)
                except (InvalidSessionKey, OSError):
                    rejected.append(rel)
                    continue
                idx = _FileIndex()
                if entry.get("config_digest") != self._config_digest:
                    # admins 变更: 旧免检摘要作废; 保留路径占位, 由首次读取/搜索
                    # 触发冷解析重建(包括不在列表扫描范围内的存量布局)。
                    rejected.append(rel)
                    self._file_cache[str(path)] = idx
                    continue
                try:
                    idx.apply_summary(entry)
                except (InvalidSessionKey, OSError, TypeError, ValueError):
                    rejected.append(rel)
                    continue
                self._file_cache[str(path)] = idx
            self._store = store
            self._tombstone_revisions.update(tombstones)
            if rejected:
                try:
                    store.delete_entries(rejected)
                except CacheStoreError:
                    pass
            self._cache_loaded = True

    def _entry_for_cache(self, idx: _FileIndex, key: str) -> dict[str, Any]:
        entry = idx.to_cache(self._rel(key))
        entry["config_digest"] = self._config_digest
        entry["writer_id"] = self._writer_id
        entry["local_version"] = idx.cache_local_version
        entry["base_revision"] = idx.cache_base_revision
        entry["revision"] = idx.cache_base_revision
        return entry

    def _rel(self, path: str | Path) -> str:
        """缓存库的条目键: 相对 data 目录的正斜杠路径。"""
        return Path(path).relative_to(self.data_dir).as_posix()

    def _is_uncommitted(self, key: str) -> bool:
        """内存有未提交修改，或正在写盘尚未提交: 读请求必须使用内存行。"""
        path = str(key)
        return path in self._dirty or self._writing.get(path, 0) > 0

    def _mark_dirty(self, key: str) -> None:
        if self._store is not None:
            self._dirty.add(str(key))
            idx = self._file_cache.get(str(key))
            if idx is not None:
                self._next_local_version += 1
                idx.cache_local_version = self._next_local_version

    def _touch(self, idx: _FileIndex) -> None:
        self._tick += 1
        idx.last_touch = self._tick

    def _invalidate_cache_store(self) -> None:
        """缓存内容损坏/不一致时整库作废并重建空库, 再回落冷解析。"""
        store, self._store = self._store, None
        if store is not None:
            store.discard()
        self._pending_cache = None
        self._tombstone_revisions.clear()
        self._last_save = 0.0
        if self._cache_path is None:
            self._cache_loaded = False
            return
        fresh = LoaderCacheStore(self._cache_path)
        try:
            fresh.open()
        except CacheStoreError:
            fresh.discard()
            self._cache_loaded = False
            return
        self._store = fresh
        self._cache_loaded = True

    def _restore_rows(self, idx: _FileIndex, key: str) -> bool:
        """把缓存库里的行填入冷索引(冷 → 热); 没有缓存/条目/读取失败返回 False。"""
        store = self._store
        if store is None:
            return False
        try:
            entry = store.load_entry(self._rel(key))
        except (CacheStoreError, ValueError):
            self._invalidate_cache_store()
            return False
        if not entry:
            return False
        summary = entry.get("summary") or {}
        try:
            idx.restore(entry)
            idx.cache_base_revision = int(entry.get("revision") or 0)
            if entry.get("writer_id") == self._writer_id:
                idx.cache_local_version = int(entry.get("local_version") or 0)
                self._next_local_version = max(
                    self._next_local_version, idx.cache_local_version,
                )
            self._refresh_summary(idx, key)
            if (idx.row_count != summary.get("row_count")
                    or idx.rows_with_mid != summary.get("rows_with_mid")
                    or idx.nomid_count != summary.get("nomid_count")
                    or idx.dup_keys != summary.get("dup_keys")
                    or idx.last_ts != summary.get("last_ts")
                    or idx.display_name != summary.get("display_name")):
                raise CacheStoreError("缓存摘要与行内容不一致")
        except Exception:
            idx.unload()
            self._invalidate_cache_store()
            return False
        return True

    @staticmethod
    def _nomid_row_key(row: dict[str, Any]) -> tuple:
        """群合并无 mid 用户行的摘要去重键: 文本只保留 SHA-256, 不驻留正文。"""
        return (
            row["time"], row["uid"],
            hashlib.sha256(row["text"].encode("utf-8")).hexdigest(),
        )

    @staticmethod
    def _summary_key(row: dict[str, Any]) -> tuple:
        """行里参与摘要的字段(归属 bot 与归档位置不参与)。"""
        return (row["kind"], row["mid"], row["uid"], row["nick"], row["text"],
                row["time"])

    def _peek_rows(self, key: str) -> list[dict[str, Any]] | None:
        """把缓存库里该文件已发布的行读成 dict(搜索用); 不改变冷/热状态。"""
        if self._store is None:
            return None
        try:
            packed = self._store.load_rows(self._rel(key))
        except (CacheStoreError, ValueError):
            self._invalidate_cache_store()
            return None
        if packed is None:
            return None
        return [dict(zip(_ROW_FIELDS, item)) for item in packed]

    def _refresh_summary(self, idx: _FileIndex, key: str) -> None:
        """解析后更新摘要(标量计数/显示名; 身份集合仅热索引持有, 淘汰即清空)。

        冷摘要只保留标量; 分类与免检在缓存可用时查询 SQLite identities 表,
        搜索全文由 to_cache 计算并写 SQLite, 均不驻留内存。只处理本次新增/替换
        的行, 不扫描其余已发布行(#186: 大文件上的迟到归属改判必须与行数无关);
        文件被重读或行从缓存恢复时全量重建。重建后行即可被淘汰。
        """
        path = Path(key)
        merged = self._is_merged_path(path)
        sk = (session_key(MERGED_BOT_ID, "group", path.stem) if merged
              else session_key(path.parts[-3], path.parts[-2], path.stem))
        if idx._summary_valid and not idx._rebuilt:
            # 同一条消息的重推/归属改判: 一删一增且摘要字段相同 → 摘要不变
            replaced = Counter(self._summary_key(row) for row in idx._removed)
            fresh = []
            for row in idx._added:
                mark = self._summary_key(row)
                if replaced[mark]:
                    replaced[mark] -= 1
                else:
                    fresh.append(row)
            if not sum(replaced.values()):
                for row in fresh:
                    self._summary_add(idx, sk, merged, row)
                idx._added = []
                idx._removed = []
                return
        self._summary_rebuild(idx, sk, merged)

    def _summary_rebuild(self, idx: _FileIndex, sk: str, merged: bool) -> None:
        rows = idx.rows
        merged_rows = self._merged_dedup(rows) if merged else None
        mids: list[int] = []
        others: set[str] = set()
        fingerprints: set[str] = set()
        keys: Counter = Counter()
        for row in rows:
            mid = row["mid"]
            if mid:
                value = _mid_int(mid)
                if value is None:
                    others.add(mid)
                else:
                    mids.append(value)
            else:
                fingerprints.add(self._row_identity(sk, row))
            if merged and row["kind"] != "assistant" and not mid:
                keys[self._nomid_row_key(row)] += 1
        exempt: dict[str, int] = {}
        for row in (merged_rows if merged else rows):
            if row["kind"] == "user" and row["uid"] in self._exempt_uids:
                identity = self._row_identity(sk, row)
                exempt[identity] = exempt.get(identity, 0) + 1
        mids.sort()
        idx.row_count = len(rows)
        idx.rows_with_mid = len(mids) + len(others)
        idx.dup_keys = sum(count - 1 for count in keys.values())
        idx.nomid_keys = keys
        idx.last_ts = max((row["time"] for row in rows), default=0)
        idx.display_name = (
            f"群 {sk.rsplit('/', 1)[-1]}" if merged
            else self._display_name("private", sk.rsplit('/', 1)[-1], rows)
        )
        idx.nomid_count = len(fingerprints)
        idx.mid_ids = array("q", mids)
        idx.mid_others = frozenset(others)
        idx.nomid_fps = frozenset(fingerprints)
        idx.exempt_counts = exempt
        idx._summary_valid = True
        idx._rebuilt = False
        idx._added = []
        idx._removed = []

    def _summary_add(self, idx: _FileIndex, sk: str, merged: bool,
                     row: dict[str, Any]) -> None:
        """把一条新发布的行并入摘要(不触碰其它行)。"""
        idx.row_count += 1
        mid = row["mid"]
        identity = None
        if mid:
            idx.rows_with_mid += 1
            value = _mid_int(mid)
            if value is None:
                idx.mid_others = idx.mid_others | {mid}
            elif not len(idx.mid_ids) or value > idx.mid_ids[-1]:
                idx.mid_ids.append(value)  # 绝大多数新消息的 ID 递增: 直接追加
            else:
                idx.mid_ids = array("q", sorted(list(idx.mid_ids) + [value]))
        else:
            identity = self._row_identity(sk, row)
            if identity not in idx.nomid_fps:
                idx.nomid_fps = idx.nomid_fps | {identity}
                idx.nomid_count += 1
        first_of_key = True
        if merged and row["kind"] != "assistant" and not mid:
            mark = self._nomid_row_key(row)
            first_of_key = not idx.nomid_keys[mark]
            if not first_of_key:
                idx.dup_keys += 1  # 群合并会话里会被兜底去重掉的重复行
            idx.nomid_keys[mark] += 1
        if row["time"] > idx.last_ts:
            idx.last_ts = row["time"]
        if not merged and row["kind"] == "user" and row.get("nick"):
            idx.display_name = row["nick"]
        if (first_of_key and row["kind"] == "user"
                and row["uid"] in self._exempt_uids):
            identity = identity or self._row_identity(sk, row)
            idx.exempt_counts[identity] = idx.exempt_counts.get(identity, 0) + 1

    def _unload_locked(self, key: str, idx: _FileIndex) -> bool:
        """淘汰一个热索引(须持锁): 有未落盘增量先同步落盘, 写失败则保留不淘汰。"""
        if key in self._dirty:
            if self._store is not None:
                try:
                    rejected = self._store.write_entries(
                        [self._entry_for_cache(idx, key)]
                    )
                except (CacheStoreError, ValueError):
                    return False
                if rejected:
                    # CAS 冲突: 保留 dirty 与行, 由下一次保存按最新 history 刷新后重试。
                    return False
            self._dirty.discard(key)
        idx.unload()
        path = Path(key)
        if path.parent.name == "group" and path.parent.parent.name == "history":
            self._merged_cache.pop(path.stem, None)  # 该列表引用着行, 一并释放
        return True

    def _release_if_oversized_locked(self, key: str, idx: _FileIndex) -> bool:
        """单个文件自身超过行预算时, 用完即卸载, 不因 keep 永久常驻。"""
        if not idx.loaded or self._file_cache.get(key) is not idx:
            return False
        weight = len(idx.rows) + len(idx.pending_references)
        if weight <= self._HOT_ROW_BUDGET and self._HOT_FILE_BUDGET >= 1:
            return False
        return self._unload_locked(key, idx)

    def _evict_locked(self, *, keep: _FileIndex) -> None:
        """热索引超出预算时淘汰最近最少使用者(当前正在使用的不淘汰)。"""
        hot = [(key, idx) for key, idx in self._file_cache.items() if idx.loaded]
        while True:
            size = sum(len(idx.rows) + len(idx.pending_references) for _, idx in hot)
            if len(hot) <= self._HOT_FILE_BUDGET and size <= self._HOT_ROW_BUDGET:
                return
            victims = [(key, idx) for key, idx in hot if idx is not keep]
            if not victims:
                return
            key, victim = min(victims, key=lambda item: item[1].last_touch)
            if not self._unload_locked(key, victim):
                return
            hot.remove((key, victim))

    # ── 缓存落盘 ─────────────────────────────────────────────

    def flush_cache(self) -> None:
        """立即落盘(进程退出前用): 等后台保存线程结束, 再补一次同步保存; 不关闭连接。"""
        thread = self._save_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=30.0)
        self._save_cache(force=True)

    def close(self) -> None:
        """落盘并关闭缓存库; 之后不再持久化(内存中的数据仍可读)。"""
        self.flush_cache()
        with self._lock:
            store, self._store = self._store, None
        if store is not None:
            store.close()

    def _maybe_save_cache(self) -> None:
        """有增量的文件按节流间隔后台落盘(只重写这些文件, 不占用请求线程)。"""
        if self._store is None or not self._dirty:
            return
        now = time.time()
        if now - self._last_save < self._SAVE_MIN_INTERVAL:
            return
        self._last_save = now  # 先占位, 防并发重复触发
        self._spawn_save()

    def _spawn_save(self) -> None:
        """后台落盘(只序列化有增量的文件, 不让请求线程等)。"""
        with self._lock:
            if self._saving:
                return
            self._saving = True

        def _run() -> None:
            try:
                self._save_cache(force=True)
            finally:
                with self._lock:
                    self._saving = False

        thread = threading.Thread(
            target=_run, name="review-loader-save", daemon=True,
        )
        self._save_thread = thread
        thread.start()

    def _refresh_rejected_locked(self, rejected: dict[str, int]) -> None:
        """CAS 冲突后按当前 history 刷新索引, 更新基线 revision 并重新标脏。"""
        for cache_path, existing_revision in rejected.items():
            path = Path(cache_path)
            key = str(path if path.is_absolute() else self.data_dir / path)
            idx = self._file_cache.get(key)
            if idx is None:
                continue  # 已删除/已写墓碑, 无需再覆盖
            try:
                loaded = self._read_file_index(Path(key))
            except (OSError, ValueError):
                loaded = None
            if loaded is None or not loaded.loaded:
                if self._file_cache.get(key) is idx:
                    self._dirty.add(key)  # 暂时读失败: 保留下次重试
                continue
            loaded.cache_base_revision = int(existing_revision)
            self._next_local_version += 1
            loaded.cache_local_version = self._next_local_version
            self._dirty.add(key)

    def _save_cache(self, force: bool = False) -> None:
        """把有增量的文件写入缓存库: 锁内只做快照(行字段复制), 写盘在锁外。

        写盘期间路径留在 _writing, 读/分类/搜索仍用内存行; 提交成功清分类缓存;
        写失败保留重试; CAS 冲突按当前 history 刷新被拒条目、更新基线 revision
        并有限重试, 不静默丢弃 dirty path。
        """
        store = self._store
        if store is None:
            return
        for attempt in range(4):
            with self._lock:
                if not self._dirty:
                    return
                if attempt == 0 and not force and time.time() - self._last_save < self._SAVE_MIN_INTERVAL:
                    return
                paths, self._dirty = self._dirty, set()
                snapshot: list[tuple[str, dict[str, Any]]] = []
                for path in sorted(paths):
                    idx = self._file_cache.get(path)
                    if idx is None or not idx.loaded:
                        continue  # 已删除(库内同步删除)或尚未加载
                    try:
                        entry = self._entry_for_cache(idx, path)
                    except ValueError:
                        continue
                    snapshot.append((path, entry))
                    self._writing[path] += 1
                self._last_save = time.time()
            if not snapshot:
                return
            try:
                rejected = store.write_entries([entry for _path, entry in snapshot])
            except CacheStoreError:
                with self._lock:
                    for path, _entry in snapshot:
                        self._writing[path] -= 1
                        if self._writing[path] <= 0:
                            del self._writing[path]
                    self._dirty.update(paths)  # 写失败 → 留到下次重试
                return
            with self._lock:
                self._pending_cache = None  # 提交后使阻塞期间的分类结果失效
                if rejected:
                    self._refresh_rejected_locked(rejected)
                for path, _entry in snapshot:
                    self._writing[path] -= 1
                    if self._writing[path] <= 0:
                        del self._writing[path]
                if not rejected:
                    return

    # ── 目录工具 ─────────────────────────────────────────────

    def _hist_base(self) -> Path:
        return self.data_dir / "history"

    def _restored_history_path(self, rel: str) -> Path:
        """Accept only canonical cache keys for supported history layouts."""
        parts = rel.split("/")
        if len(parts) == 3 and parts[:2] == ["history", "group"]:
            bot_id, chat_type, name = MERGED_BOT_ID, "group", parts[2]
        elif len(parts) == 4 and parts[0] == "history" and parts[1] != MERGED_BOT_ID:
            bot_id, chat_type, name = parts[1:]
        else:
            raise InvalidSessionKey("bad cached history path")
        if not name.endswith(".jsonl"):
            raise InvalidSessionKey("bad cached history path")
        # Reuse both session validation and resolved containment, including links.
        return self.history_path(session_key(bot_id, chat_type, name[:-6]))

    def _checked_history_path(self, path: Path) -> Path:
        """Resolve links for containment, retaining the lexical cache key."""
        try:
            if not path.resolve().is_relative_to(self._hist_base().resolve()):
                raise InvalidSessionKey("path outside history")
        except (OSError, RuntimeError) as exc:
            raise InvalidSessionKey("invalid history path") from exc
        return path

    def history_path(self, sk: str) -> Path:
        bot_id, chat_type, chat_id = parse_session_key(sk)
        if bot_id == MERGED_BOT_ID and chat_type == "group":
            # 群聊合并会话: 单文件 data/history/group/{群号}.jsonl
            path = self._hist_base() / "group" / f"{chat_id}.jsonl"
        else:
            path = self._hist_base() / bot_id / chat_type / f"{chat_id}.jsonl"
        return self._checked_history_path(path)

    def _group_file(self, group_id: str) -> Path:
        """群聊合并归档文件 data/history/group/{群号}.jsonl。"""
        return self._checked_history_path(
            self._hist_base() / "group" / f"{group_id}.jsonl",
        )

    # ── bot 元信息 ───────────────────────────────────────────

    def _bot_meta(self) -> dict[str, dict[str, Any]]:
        """{bot_id: {"nickname":…, "qq":…}} — 从 data/bots/{id}/config.json 读。"""
        now = time.time()
        with self._lock:
            if self._meta_cache and now - self._meta_cache[0] < SCAN_TTL:
                return self._meta_cache[1]
            result: dict[str, dict[str, Any]] = {}
            bots_dir = self.data_dir / "bots"
            if bots_dir.exists():
                for d in sorted(bots_dir.iterdir()):
                    cfg_file = d / "config.json"
                    if not cfg_file.is_file():
                        continue
                    try:
                        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    result[d.name] = {
                        "nickname": str(cfg.get("nickname") or "") or d.name,
                        "qq": str(cfg.get("qq") or ""),
                    }
            self._meta_cache = (now, result)
            return result

    def bot_nicknames(self) -> dict[str, str]:
        return {b: m["nickname"] for b, m in self._bot_meta().items()}

    def bot_self_id(self, bot_id: str) -> str:
        """bot 的 QQ 号(群聊 @/引用过滤的 self_id 兜底)。"""
        return self._bot_meta().get(bot_id, {}).get("qq", "")

    # ── history 增量解析 ─────────────────────────────────────

    @staticmethod
    def _anchors_match(path: Path, idx: _FileIndex) -> bool:
        """身份元数据完全相同时, 用头/尾小锚点复核内容是否真的没变。"""
        head, tail = idx.head_anchor, idx.tail_anchor
        if not head and not tail:
            return True
        try:
            with open(path, "rb") as fh:
                if head and fh.read(len(head)) != head:
                    return False
                if tail:
                    fh.seek(max(0, idx.offset - len(tail)))
                    if fh.read(len(tail)) != tail:
                        return False
        except OSError:
            return False
        return True

    def _content_unchanged(self, path: Path, idx: _FileIndex) -> bool:
        """身份未变时确认内容未变(锚点复核 + 按身份缓存, 大文件跳过)。

        同一身份(含 ChangeTime)下重复读索引时直接复用上次复核结论, 不再
        为每个请求打开文件 seek 首尾; 超过 _ANCHOR_VERIFY_MAX_BYTES 的文件
        不做锚点复核。缓存随 reset()/identity 变化失效(issue #136 review N4)。
        """
        ident = idx.identity()
        if idx.verified_identity == ident:
            return True
        if idx.size > self._ANCHOR_VERIFY_MAX_BYTES:
            idx.verified_identity = ident
            return True
        if self._anchors_match(path, idx):
            idx.verified_identity = ident
            return True
        return False

    def _is_append_only(
        self, idx: _FileIndex, path: Path, size: int, inode: int,
    ) -> bool:
        """新文件状态是否只是在已解析前缀后"纯追加"。

        返回 False → 必须全量重读, 否则复用旧 rows 会漏审(issue #133):
          - 截断/变短: 前缀可能已变;
          - inode 变化: os.replace/rename 等长替换;
          - 长度不变但 mtime/ctime 变化: 就地等长重写;
          - 长度变长但已消费前缀的 SHA-256 不匹配: 前缀被改写(伪追加)。

        无外部写入协议时, 仅凭 metadata/首尾采样无法证明中段没有改写。
        因此每次增长都流式校验整个已消费前缀(O(offset) I/O, 有界内存),
        只有校验通过后才增量解析新字节; 相同身份的热读仍不回读文件。
        """
        if idx.mtime_ns < 0 or idx.size < 0:
            return False  # 从未解析过
        if size < idx.size or size < idx.offset:
            return False  # 截断/变短
        if idx.inode and inode and idx.inode != inode:
            return False  # 替换为另一个文件, 即使长度相同
        if size == idx.size:
            # 身份前面已确认不同; 长度不变 → 内容/元数据被改写。
            return False
        if not idx.prefix_digest:
            return False  # 缺少完整前缀摘要时不能证明纯追加
        hasher = hashlib.sha256()
        remaining = idx.offset
        try:
            with open(path, "rb") as fh:
                while remaining:
                    block = fh.read(min(self._PREFIX_READ_CHUNK, remaining))
                    if not block:
                        return False
                    hasher.update(block)
                    remaining -= len(block)
        except OSError:
            return False
        if hasher.hexdigest() != idx.prefix_digest:
            return False
        idx.prefix_hasher = hasher
        return True

    @staticmethod
    def _same_identity(
        idx: _FileIndex, mtime_ns: int, size: int, inode: int,
        ctime_ns: int, change_ns: int,
    ) -> bool:
        """身份是否未变; ChangeTime 不可得(非 Windows/权限受限)时忽略该项。"""
        if (idx.mtime_ns, idx.size, idx.inode, idx.ctime_ns) != (
            mtime_ns, size, inode, ctime_ns,
        ):
            return False
        if idx.change_ns >= 0 and change_ns >= 0:
            return idx.change_ns == change_ns
        return True

    def _forget_file(self, path: Path) -> None:
        """已观察到删除时撤销该文件及派生缓存, 不依赖重建后的 inode/时钟。"""
        with self._lock:
            idx = self._file_cache.pop(str(path), None)
            if idx is None:
                return
            if path.parent.name == "group" and path.parent.parent.name == "history":
                self._merged_cache.pop(path.stem, None)
            self._pending_cache = None
            self._scan_cache = None
            key = str(path)
            self._dirty.discard(key)
            if self._store is not None:
                self._next_local_version += 1
                idx.cache_local_version = self._next_local_version
                try:
                    self._store.delete_entries(
                        [self._rel(key)], writer_id=self._writer_id,
                        local_version=idx.cache_local_version,
                    )
                except (CacheStoreError, ValueError):
                    pass  # 删除失败时旧条目将在加载/恢复时被拒绝或重建

    def _read_file_index(self, path: Path, *, need_rows: bool = True) -> _FileIndex | None:
        """读一个 history 文件的索引(增量: 只解析新增字节)。损坏返回 None。

        返回的索引总带有元数据与摘要; ``need_rows`` 时行一定在内存(冷则从
        缓存库恢复, 没有缓存就全量重读)。文件没有变化且不需要行时不触碰
        行数据, 所以会话列表/计数/搜索的内存与 history 规模无关。
        首次调用会先打开缓存库; 有增量时标脏并按节流落盘。
        文件身份 = (mtime_ns, size, inode, ctime_ns), 只有确认"纯追加"时才
        增量解析; 替换/等长重写/截断/前缀改写一律全量重读, 防止 rows 与
        派生缓存继续复用旧内容(issue #133)。
        """
        self._ensure_cache_loaded()
        try:
            self._checked_history_path(path)
        except InvalidSessionKey:
            self._forget_file(path)
            return None
        try:
            st = path.stat()
        except FileNotFoundError:
            self._forget_file(path)
            return None
        except OSError:
            return None
        key = str(path)
        with self._lock:
            idx = self._file_cache.get(key)
            if idx is None:
                idx = _FileIndex()
                try:
                    idx.cache_base_revision = self._tombstone_revisions.get(
                        self._rel(key), 0,
                    )
                except ValueError:
                    idx.cache_base_revision = 0
                self._file_cache[key] = idx
            mtime = st.st_mtime
            mtime_ns = int(st.st_mtime_ns)
            ctime_ns = int(st.st_ctime_ns)
            change_ns = _file_change_time_ns(path)
            size = int(st.st_size)
            inode = int(st.st_ino)
            # 元数据完全一致时, 首次加载/缓存载入后先做一次头/尾锚点复核
            # (Windows 上保持 mtime 的等长就地重写没有元数据信号); 复核通过后
            # 把当前 identity 记入 verified_identity, 同身份的后续读取直接复用
            # 结论、不再读锚点(大文件则始终跳过锚点)。因此"同一 ChangeTime
            # tick 内、等长且恢复 mtime"的首尾就地改写不再被发现, 这是明确
            # 接受的取舍(issue #133, #136 N4)。
            unchanged = (
                idx.mtime_ns >= 0
                and self._same_identity(idx, mtime_ns, size, inode, ctime_ns, change_ns)
                and self._content_unchanged(path, idx)
            )
            if unchanged and (idx.loaded or not need_rows):
                # 文件没变: 不需要行就不加载(摘要足以回答总数/时间/显示名)
                self._touch(idx)
                if not need_rows:
                    self._release_if_oversized_locked(key, idx)
                return idx
            if not idx.loaded:
                # 冷索引: 有缓存则恢复行(与已存元数据一致), 再走下面的身份校验;
                # 没有可用缓存则回到"从未解析", 由全量重读重建。未提交/正在
                # 写盘的路径不能从旧 SQLite 快照恢复, 直接从当前 history 重建。
                if not self._is_uncommitted(key) and self._restore_rows(idx, key):
                    if unchanged:
                        self._touch(idx)
                        self._evict_locked(keep=idx)
                        if not need_rows:
                            self._release_if_oversized_locked(key, idx)
                        return idx
                else:
                    idx.reset()
                    idx.mtime = -1.0
                    idx.mtime_ns = -1
                    idx.size = -1
                    idx.inode = 0

            rewrite = not self._is_append_only(
                idx, path, size, inode,
            )
            if rewrite:
                # 文件被截断/替换/就地改写 → 旧解析结果作废, 全量重读
                idx.reset()
            try:
                # offset 是字节偏移: 必须二进制读、按字节切分再解码。文本模式下
                # 用字符下标累加 offset 会在含中文(多字节 UTF-8)的文件上 seek
                # 到字符中间, 下次读取 UnicodeDecodeError, 整个会话列表 500。
                with open(path, "rb") as fh:
                    start_offset = idx.offset
                    if start_offset:
                        fh.seek(start_offset)
                    new_bytes = fh.read()
                # 只消费到最后一个换行: 跨分块写入的半行留到下次(文件增长后)
                # 再解析, 避免"丢弃半行 + 已推进 offset"导致该行永久漏审
                # (issue #8 第 5 点/半行问题)。
                cut = new_bytes.rfind(b"\n")
                if cut >= 0:
                    new_bytes = new_bytes[: cut + 1]
                    idx.offset = start_offset + cut + 1
                    idx.prefix_hasher.update(new_bytes)
                    idx.prefix_digest = idx.prefix_hasher.hexdigest()
                    if not idx.head_anchor and start_offset == 0:
                        idx.head_anchor = new_bytes[: self._TAIL_ANCHOR_BYTES]
                    idx.tail_anchor = (
                        idx.tail_anchor + new_bytes
                    )[-self._TAIL_ANCHOR_BYTES:]
                else:
                    new_bytes = b""
                    idx.offset = start_offset
                idx.mtime = mtime
                idx.mtime_ns = mtime_ns
                idx.ctime_ns = ctime_ns
                idx.change_ns = change_ns
                idx.size = size
                idx.inode = inode
            except FileNotFoundError:
                self._forget_file(path)
                return None
            except OSError:
                return None
            # 换行符在 UTF-8 中不会出现在多字节序列内, 切分点总在字符边界;
            # 个别坏字节只影响所在行(替换后该行 JSON 解析失败被跳过)。
            # 布局判定: history/group/{群号}.jsonl 为群合并文件(倒数第三段是
            # "history"); 其余为 per-bot 文件 {bot_id}/{private|group}/{id}.jsonl
            merged_group = (
                len(path.parts) >= 3
                and path.parts[-3] == "history" and path.parts[-2] == "group"
            )
            if merged_group:
                chat_type = "group"
            else:
                chat_type = path.parts[-2]
                self_id = self.bot_self_id(path.parts[-3])
            reference_keys: set[tuple[str, str]] = set()
            position = start_offset
            for raw_line in new_bytes.splitlines(keepends=True):
                line_position = position
                position += len(raw_line)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("post_type") == "message_sent":
                    mid = str(event.get("message_id") or "").strip()
                    if mid:
                        reference_keys.add(("reply", mid))
                    if merged_group and event.get("self_id"):
                        bot = str(event.get("bot_id") or "").strip()
                        if not bot:
                            bot = self._bot_by_self_id(str(event["self_id"])) or "bot"
                        if bot not in idx.bot_self_ids:
                            reference_keys.add(("at", str(event["self_id"])))
                if merged_group:
                    row = self._parse_merged_line(event, idx, position=line_position)
                else:
                    row = self._parse_line(
                        event, chat_type, self_id, idx.bot_mids, path.parts[-3],
                        index=idx, position=line_position,
                    )
                if row is None:
                    continue
                row["_position"] = line_position
                idx.accept_row(row)
            resolved = self._resolve_references(
                idx, reference_keys, merged_group,
                "" if merged_group else path.parts[-3],
                "" if merged_group else self_id,
            )
            if new_bytes or resolved or rewrite:
                idx.generation += 1
                self._refresh_summary(idx, key)
                self._mark_dirty(key)
            idx.loaded = True  # 行刚解析过, 一定在内存
            # 刚读过内容, 当前身份下的锚点复核必然成立 → 记录, 下次请求免复核。
            idx.verified_identity = idx.identity()
            self._touch(idx)
            self._evict_locked(keep=idx)
            if not need_rows:
                self._release_if_oversized_locked(key, idx)
            return idx

    def _parse_line(
        self, line: str | dict[str, Any], chat_type: str, self_id: str,
        bot_mids: set[str], bot_id: str = "", *,
        index: _FileIndex | None = None, position: int = 0,
    ) -> dict[str, Any] | None:
        """解析一行历史事件 → 过滤后的行(群聊只留 bot 相关); 不入审返回 None。"""
        try:
            d = line if isinstance(line, dict) else json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(d, dict):
            return None
        post_type = d.get("post_type")
        if post_type == "message_sent":
            kind = "assistant"
        elif post_type == "message":
            kind = "user"
        else:
            return None

        mid = str(d.get("message_id") or "").strip()
        ts = int(d.get("time") or 0)
        text, image_url = _render_message(d.get("message"))
        if not text and not image_url:
            return None

        if kind == "assistant":
            # 来源过滤: "auto"=命令/插件等机械内容(欢迎/禁言通知/点赞结果等),
            # 不参与审核; "llm"=LLM 生成; 旧数据无标记 → 保留待审(历史兼容)。
            # ID 登记必须先于 source 过滤(issue #8 第 3 点): 用户引用一条 auto
            # 消息提问时, 该 ID 需被识别为 bot 发言, 否则引用消息被丢弃漏审。
            if mid:
                bot_mids.add(mid)
            if str(d.get("source") or "") == "auto":
                return None
            sender = d.get("sender") or {}
            nick = str(sender.get("nickname") or "").strip()
            return {
                "kind": "assistant", "mid": mid, "uid": "",
                "nick": nick, "text": text, "image_url": image_url, "time": ts,
                "bot": bot_id, "source": str(d.get("source") or ""),
            }

        # 用户消息 — 指令(/开头, ping)是机械输入, 不参与审核
        t = text.strip()
        if t.startswith("/") or t.lower() == "ping":
            return None
        sender = d.get("sender") or {}
        uid = str(d.get("user_id") or sender.get("user_id") or "")
        nick = str(sender.get("card") or sender.get("nickname") or "").strip() or uid
        row = {
            "kind": "user", "mid": mid, "uid": uid,
            "nick": nick, "text": text, "image_url": image_url, "time": ts,
            "bot": bot_id, "source": "", "_position": position,
        }
        if chat_type == "group":
            hit = self._user_hits_bot(d.get("message"), self_id, bot_mids)
            if index is not None:
                self._remember_reference(index, row, d.get("message"), pending=not hit)
            if not hit:
                return None
        return row

    @staticmethod
    def _user_hits_bot(message: Any, self_id: str, bot_mids: set[str]) -> bool:
        """群消息是否 @ 本 bot 或引用本 bot 发言。"""
        for seg in message_segments(message):
            if not isinstance(seg, dict):
                continue
            data = seg.get("data") or {}
            if seg.get("type") == "at":
                if self_id and str(data.get("qq") or "") == self_id:
                    return True
            elif seg.get("type") == "reply":
                if str(data.get("id") or "") in bot_mids:
                    return True
        return False

    # ── 群合并文件解析(history/group/{群号}.jsonl) ────────────

    def _parse_merged_line(
        self, line: str | dict[str, Any], idx: "_FileIndex", *, position: int = 0,
    ) -> dict[str, Any] | None:
        """解析群合并文件一行 → 过滤后的行(只留 bot 相关); 不入审返回 None。

        bot 归属: message_sent 行取行内 bot_id(旧数据无该字段时按 self_id
        反查); 用户行按 @/引用 命中判定, 同时命中多只 bot 时取 bot_id 排序
        最靠前者。
        """
        try:
            d = line if isinstance(line, dict) else json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(d, dict):
            return None
        post_type = d.get("post_type")
        if post_type == "message_sent":
            kind = "assistant"
        elif post_type == "message":
            kind = "user"
        else:
            return None

        mid = str(d.get("message_id") or "").strip()
        ts = int(d.get("time") or 0)
        text, image_url = _render_message(d.get("message"))
        if not text and not image_url:
            return None

        if kind == "assistant":
            # 来源过滤: "auto"=命令/插件等机械内容, 不参与审核;
            # "llm"=LLM 生成; 旧数据无标记 → 保留待审(历史兼容)。
            source = str(d.get("source") or "")
            bot = str(d.get("bot_id") or "").strip()
            if not bot:
                bot = self._bot_by_self_id(str(d.get("self_id") or "")) or "bot"
            # Bot 消息 ID 登记与"是否入审正文"解耦(issue #8 第 3 点):
            # 用户【引用】一条 auto 消息提问时, 该消息需要被识别为 bot 发言,
            # 否则会被当成用户消息丢弃。因此先登记 ID, 再按 source 决定是否入审。
            if mid:
                idx.bot_mids.add(mid)
                idx.bot_mids_by_bot.setdefault(bot, set()).add(mid)
            self_id = str(d.get("self_id") or "")
            if self_id:
                prev = idx.bot_self_ids.get(bot)
                idx.bot_self_ids[bot] = self_id if not prev else prev
            if bot not in idx.bots:
                idx.bots.append(bot)
            if source == "auto":
                # 机械内容不入审, 但 ID 已登记(见上)
                return None
            sender = d.get("sender") or {}
            nick = str(sender.get("nickname") or "").strip()
            return {
                "kind": "assistant", "mid": mid, "uid": "",
                "nick": nick, "text": text, "image_url": image_url, "time": ts,
                "bot": bot, "source": source,
            }

        # 用户消息 — 指令(/开头, ping)是机械输入, 不参与审核
        t = text.strip()
        if t.startswith("/") or t.lower() == "ping":
            return None
        # 用户消息 — 群聊需 @ 某只 bot 或引用某只 bot 的发言
        hit_bot = self._user_hits_any_bot(d.get("message"), idx)
        sender = d.get("sender") or {}
        uid = str(d.get("user_id") or sender.get("user_id") or "")
        nick = str(sender.get("card") or sender.get("nickname") or "").strip() or uid
        row = {
            "kind": "user", "mid": mid, "uid": uid,
            "nick": nick, "text": text, "image_url": image_url, "time": ts,
            "bot": hit_bot or "", "source": "", "_position": position,
        }
        self._remember_reference(idx, row, d.get("message"), pending=hit_bot is None)
        return row if hit_bot is not None else None

    @staticmethod
    def _remember_reference(idx: _FileIndex, row, message, *, pending: bool) -> None:
        ats, replies = [], []
        for segment in message_segments(message):
            if not isinstance(segment, dict):
                continue
            data = segment.get("data") or {}
            if segment.get("type") == "at" and data.get("qq"):
                ats.append(str(data["qq"]))
            elif segment.get("type") == "reply" and data.get("id"):
                replies.append(str(data["id"]))
        if ats or replies:
            idx.track_reference(row, tuple(ats), tuple(replies), pending=pending)

    def _resolve_references(self, idx, keys, merged: bool, bot_id: str, self_id: str) -> bool:
        positions: set[int] = set()
        for key in keys:
            positions.update(idx.reference_lookup.get(key, ()))
        changed = False
        added = False
        for position in sorted(positions):
            old = idx.reference_rows.get(position)
            if old is None:  # An earlier candidate may have displaced this copy.
                continue
            ats, replies = idx.reference_targets[position]
            message = ([{"type": "at", "data": {"qq": x}} for x in ats]
                       + [{"type": "reply", "data": {"id": x}} for x in replies])
            if merged:
                owner = self._user_hits_any_bot(message, idx)
            else:
                owner = bot_id if self._user_hits_bot(message, self_id, idx.bot_mids) else None
            if owner is None:
                continue
            row = {**old, "bot": owner}
            if position in idx.pending_references:
                if not idx.accept_row(row):
                    continue
                added = True
            elif owner != old["bot"]:
                # Copy on reassignment: published rows and cache snapshots stay immutable.
                idx.accept_row(row)
            else:
                continue
            changed = True
        if added:
            idx.rows.sort(key=lambda row: row["_position"])
            idx.reindex_rows()
        return changed

    def _user_hits_any_bot(self, message: Any, idx: "_FileIndex") -> str | None:
        """群消息命中的 bot(未命中返回 None)。

        bot 上下文 = 文件内出现过的 bot(message_sent 行自带 self_id)∪
        bots 配置目录; 按 bot_id 排序保证归属判定确定性。
        """
        ctx: dict[str, str] = {}
        for bot, qq in idx.bot_self_ids.items():
            if bot:
                ctx[bot] = str(qq)
        for bot, meta in self._bot_meta().items():
            if bot not in ctx:
                ctx[bot] = str(meta.get("qq") or "")
        for bot in sorted(ctx):
            if self._user_hits_bot(message, ctx[bot], idx.bot_mids_by_bot.get(bot, set())):
                return bot
        return None

    def _bot_by_self_id(self, self_id: str) -> str:
        """QQ 号 → bot_id(bots 配置反查; 查不到返回空)。"""
        if not self_id:
            return ""
        for bot, meta in self._bot_meta().items():
            if str(meta.get("qq") or "") == self_id:
                return bot
        return ""

    # ── 会话扫描 ─────────────────────────────────────────────

    def list_sessions(self, force: bool = False) -> list[dict[str, Any]]:
        """全部会话概要(短 TTL 缓存)。

        返回: session_key/bot_id/chat_type/chat_id/mtime/
              total(入审消息数)/last_ts/display_name
        """
        now = time.time()
        if not force and self._scan_cache and now - self._scan_cache[0] < SCAN_TTL:
            return self._scan_cache[1]

        self._ensure_cache_loaded()
        result: list[dict[str, Any]] = []
        base = self._hist_base()
        if base.exists():
            for bot_dir in sorted(base.iterdir()):
                if not bot_dir.is_dir():
                    continue
                private_dir = bot_dir / "private"
                if private_dir.is_dir():
                    for f in sorted(private_dir.glob("*.jsonl")):
                        # 文件没变时不加载行: 总数/最后时间/显示名都取自摘要
                        idx = self._read_file_index(f, need_rows=False)
                        if not idx or not idx.row_count:
                            continue
                        result.append({
                            "session_key": session_key(
                                bot_dir.name, "private", f.stem,
                            ),
                            "bot_id": bot_dir.name,
                            "chat_type": "private",
                            "chat_id": f.stem,
                            "mtime": f.stat().st_mtime,
                            "total": idx.session_total(False),
                            "last_ts": idx.last_ts,
                            "display_name": idx.display_name,
                        })
            # 群聊: 合并文件 history/group/{群号}.jsonl(单文件, 写侧已去重)
            merged_dir = base / "group"
            if merged_dir.is_dir():
                for f in sorted(merged_dir.glob("*.jsonl")):
                    idx = self._read_file_index(f, need_rows=False)
                    if not idx or not idx.row_count:
                        continue
                    result.append({
                        "session_key": session_key(MERGED_BOT_ID, "group", f.stem),
                        "bot_id": MERGED_BOT_ID,
                        "chat_type": "group",
                        "chat_id": f.stem,
                        "mtime": f.stat().st_mtime,
                        # total 用兜底去重后的数量(无 mid 的重复用户消息只算一次)
                        "total": idx.session_total(True),
                        "last_ts": idx.last_ts,
                        "display_name": f"群 {f.stem}",
                        "bots": list(idx.bots),
                    })
        # glob 不会返回已删除路径; 仍须清掉此前索引, 包括从缓存库恢复的项。
        with self._lock:
            for cached_path in list(self._file_cache):
                path = Path(cached_path)
                try:
                    path.stat()
                except FileNotFoundError:
                    self._forget_file(path)
                except OSError:
                    pass
            self._scan_cache = (now, result)
        self._maybe_save_cache()
        return result

    @staticmethod
    def _display_name(
        chat_type: str, chat_id: str, rows: list[dict[str, Any]],
    ) -> str:
        """会话显示名: 群聊=群号, 私聊=最近一条用户消息的昵称(回退 QQ 号)。"""
        if chat_type == "group":
            return f"群 {chat_id}"
        for row in reversed(rows):
            if row["kind"] == "user" and row.get("nick"):
                return row["nick"]
        return chat_id

    def filtered_rows(self, sk: str) -> list[dict[str, Any]]:
        """会话的入审行(不存在/为空返回 [])。群聊合并会话跨 bot 聚合去重。"""
        bot_id, chat_type, chat_id = parse_session_key(sk)
        if bot_id == MERGED_BOT_ID and chat_type == "group":
            return self._merged_rows(chat_id)
        path = self.history_path(sk)
        with self._lock:
            # 读索引与取行在同一段持锁内完成, 中间不会被淘汰
            idx = self._read_file_index(path)
            if not idx:
                return []
            rows = list(idx.rows)
            self._maybe_save_cache()
            self._release_if_oversized_locked(str(path), idx)
            return rows

    def _merged_rows(self, group_id: str) -> list[dict[str, Any]]:
        """群聊合并会话的行: 单文件解析结果按时间排序 + 兜底去重。

        解析时已按 message_id 去重(seen_mids); 用户消息无 mid 时按
        (time, uid, text) 兜底去重 —— 覆盖重启窗口内可能的重复写入。
        bot 发言不做内容级去重。
        """
        path = self._group_file(group_id)
        with self._lock:
            idx = self._read_file_index(path)
            if not idx:
                return []
            out = self._merged_index_rows(group_id, idx)
            self._release_if_oversized_locked(str(path), idx)
            return out

    @staticmethod
    def _is_merged_path(path: Path) -> bool:
        """是否群聊合并归档 history/group/{群号}.jsonl(倒数第二段是 group)。"""
        return len(path.parts) >= 3 and path.parts[-3] == "history" and path.parts[-2] == "group"

    @staticmethod
    def _merged_dedup(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """群合并行: 按时间排序 + 兜底去重(与 _merged_index_rows 同一规则)。"""
        out: list[dict[str, Any]] = []
        seen: set[Any] = set()
        for row in sorted(rows, key=lambda r: r["time"]):
            if row["kind"] == "assistant":
                dk: Any = f"mid:{row['mid']}" if row["mid"] else id(row)
            else:
                dk = (row["mid"] if row["mid"]
                      else (row["time"], row["uid"], row["text"]))
            if dk in seen:
                continue
            seen.add(dk)
            out.append(row)
        return out

    def _merged_index_rows(self, group_id: str, idx: _FileIndex) -> list[dict[str, Any]]:
        """Sort/dedupe an already captured index without polling the file again."""
        path = self._group_file(group_id)
        # 派生缓存签名包含文件身份与内容代次: 等长替换/inode 变化/就地重写
        # 都会让 merged 行缓存失效(issue #133, 旧签名只有 path/mtime/size)。
        sig = ((str(path), idx.identity(), idx.generation),)
        with self._lock:
            cached = self._merged_cache.get(group_id)
            if cached and cached[0] == sig:
                return cached[1]
        out = self._merged_dedup(idx.rows)
        with self._lock:
            self._merged_cache[group_id] = (sig, out)
            self._maybe_save_cache()
        return out

    def load_entries(self, sk: str) -> list[dict[str, Any]] | None:
        """兼容入口: 会话入审行(不存在返回 None)。"""
        try:
            bot_id, chat_type, chat_id = parse_session_key(sk)
        except ValueError:
            return None
        if bot_id == MERGED_BOT_ID and chat_type == "group":
            return self._merged_rows(chat_id) or []
        path = self.history_path(sk)
        with self._lock:
            idx = self._read_file_index(path)
            if idx is None:
                return None
            rows = list(idx.rows)
            self._release_if_oversized_locked(str(path), idx)
            return rows

    def classification_counts(
        self, statuses: dict[str, dict[str, Any]], revision: int | None = None,
    ) -> dict[str, tuple[int, int, int]]:
        """Current identities -> (normal, abnormal, unreviewed), from one snapshot.

        The cache binds file generations and the status values as well as the
        store revision. Restored-away judgments never contribute to any bucket.
        """
        with self._lock:
            self.list_sessions(True)
            return self._classification_counts(statuses, revision)

    def session_classifications(self, statuses, revision=None):
        """Capture list summaries and classification buckets from the same generation."""
        with self._lock:
            sessions = self.list_sessions(True)
            return sessions, self._classification_counts(statuses, revision)

    def _classification_counts(self, statuses, revision):
        with self._lock:
            files = list(self._file_cache.items())
            files_sig = tuple(
                (path, idx.identity(), idx.generation)
                for path, idx in sorted(files)
            )
            sig: tuple | None = None
            if revision is not None:
                st_sig = tuple(
                    (sk, frozenset((fp, st.get("status", "")) for fp, st in states.items()))
                    for sk, states in sorted(statuses.items()) if states
                )
                sig = (files_sig, st_sig, int(revision))
                cached = self._pending_cache
                if cached is not None and cached[0] == sig:
                    return dict(cached[1])
            out: dict[str, tuple[int, int, int]] = {}
            for path_str, idx in files:
                path = Path(path_str)
                merged_group = self._is_merged_path(path)
                if merged_group:
                    sk = session_key(MERGED_BOT_ID, "group", path.stem)
                else:
                    if len(path.parts) < 3:
                        continue
                    sk = session_key(path.parts[-3], path.parts[-2], path.stem)
                out[sk] = self._classify_file(
                    path_str, path, idx, merged_group, sk, statuses.get(sk, {}),
                )
            if sig is not None:
                self._pending_cache = (sig, dict(out))
            return out

    def _classify_rows(self, rows: list[dict[str, Any]], sk: str,
                       states: dict[str, dict[str, Any]]) -> tuple[int, int, int]:
        seen: set[str] = set()
        exempt_ids: set[str] = set()
        normal = abnormal = other = 0
        for row in rows:
            identity = self._row_identity(sk, row)
            if row["kind"] == "user" and row["uid"] in self._exempt_uids:
                exempt_ids.add(identity)
            if identity in seen:
                continue
            seen.add(identity)
            state = states.get(identity)
            if state is not None:
                status = state.get("status")
                if status == "normal":
                    normal += 1
                elif status == "abnormal":
                    abnormal += 1
                else:
                    other += 1
        exempt = sum(1 for identity in exempt_ids if identity not in states)
        total = len(seen)
        return (normal, abnormal, max(total - normal - abnormal - other - exempt, 0))

    def _classify_file(self, path_str: str, path: Path, idx: _FileIndex,
                       merged_group: bool, sk: str,
                       states: dict[str, dict[str, Any]]) -> tuple[int, int, int]:
        """按盘上身份表或按需行计算 (normal, abnormal, unreviewed), 冷摘要不驻留身份集合。"""
        total = idx.distinct_total()
        store = self._store
        if store is not None and not self._is_uncommitted(path_str):
            try:
                rel = self._rel(path_str)
                result = store.identity_sets(rel, list(states), self._exempt_uids)
            except (CacheStoreError, ValueError):
                self._invalidate_cache_store()
            else:
                if result is not None:
                    found, exempt_ids = result
                    normal = abnormal = other = 0
                    for identity in found:
                        status = states[identity].get("status")
                        if status == "normal":
                            normal += 1
                        elif status == "abnormal":
                            abnormal += 1
                        else:
                            other += 1
                    exempt = sum(1 for identity in exempt_ids if identity not in states)
                    return (
                        normal, abnormal,
                        max(total - normal - abnormal - other - exempt, 0),
                    )
        with self._lock:
            loaded = idx if idx.loaded else self._read_file_index(path)
            if loaded is None:
                return (0, 0, total)
            try:
                rows = (self._merged_dedup(loaded.rows)
                        if merged_group else loaded.rows)
                return self._classify_rows(rows, sk, states)
            finally:
                self._release_if_oversized_locked(path_str, loaded)

    def unreviewed_counts(
        self, statuses: dict[str, dict[str, Any]], revision: int | None = None,
    ) -> dict[str, int]:
        """Compatibility projection of the shared current-identity count cache."""
        return {
            sk: counts[2]
            for sk, counts in self.classification_counts(statuses, revision).items()
            if counts[2]
        }

    def exempt_pending_counts(self, statuses: dict[str, dict[str, Any]]) -> dict[str, int]:
        """{session_key: 管理员免检且未判定的唯一身份条数} — 供待审计数扣除。"""
        if not self._exempt_uids:
            return {}
        self.list_sessions()
        out: dict[str, int] = {}
        with self._lock:
            for path_str, idx in list(self._file_cache.items()):
                path = Path(path_str)
                merged_group = self._is_merged_path(path)
                if merged_group:
                    sk = session_key(MERGED_BOT_ID, "group", path.stem)
                else:
                    sk = session_key(path.parts[-3], path.parts[-2], path.stem)
                states = statuses.get(sk, {})
                n = self._exempt_pending_file(path_str, path, idx, merged_group, sk, states)
                if n:
                    out[sk] = n
        return out

    def _exempt_pending_file(self, path_str: str, path: Path, idx: _FileIndex,
                             merged_group: bool, sk: str,
                             states: dict[str, dict[str, Any]]) -> int:
        store = self._store
        if store is not None and not self._is_uncommitted(path_str):
            try:
                rel = self._rel(path_str)
                identities = store.exempt_identities(rel, self._exempt_uids)
            except (CacheStoreError, ValueError):
                self._invalidate_cache_store()
            else:
                if identities is not None:
                    return sum(1 for identity in identities if identity not in states)
        with self._lock:
            loaded = idx if idx.loaded else self._read_file_index(path)
            if loaded is None:
                return 0
            try:
                rows = (self._merged_dedup(loaded.rows)
                        if merged_group else loaded.rows)
                identities = {
                    self._row_identity(sk, row)
                    for row in rows
                    if row["kind"] == "user" and row["uid"] in self._exempt_uids
                }
                return sum(1 for identity in identities if identity not in states)
            finally:
                self._release_if_oversized_locked(path_str, loaded)

    def search_content(
        self, q: str, bot: str = "", chat_type: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        """按内容子串搜索全部入审消息(与审核界面同一数据集)。

        持久化缓存存在时由 SQLite 的 search_text 列预筛候选文件, 正文不常驻
        内存; 内存中的增量文件直接按当前行匹配。随后只读候选文件的行逐行
        确认(冷文件只读出已发布的行), 单文件超过行预算时用完即卸载。
        搜索范围 = 会话明细能展示的范围(群聊仅 bot 相关消息)。
        返回按时间倒序的命中列表, 带条目在会话内的序号(index,
        与 filtered_rows/enrich_entries 的顺序一致), 前端据此跳页定位;
        群聊合并会话的 bot 过滤按行内 bot 归属判断。
        """
        q = (q or "").strip()
        if len(q) < 2:
            return []
        ql = q.lower()
        self.list_sessions()  # 确保文件索引已加载(幂等)
        with self._lock:
            info_map = {
                s["session_key"]: s
                for s in (self._scan_cache[1] if self._scan_cache else [])
            }
            # 先刷新所有文件的新增/变更摘要(不恢复冷行), 再查询磁盘缓存索引,
            # 这样新追加到文件的消息不会被旧的 search_text 预筛漏掉。
            views: list[tuple[str, str, str, str, str, bool]] = []
            for path_str in list(self._file_cache):
                path = Path(path_str)
                merged = self._is_merged_path(path)
                if merged:
                    ct, chat_id, bot_id = "group", path.stem, MERGED_BOT_ID
                    sk = session_key(MERGED_BOT_ID, "group", chat_id)
                    info = info_map.get(sk) or {}
                    if bot and bot not in (info.get("bots") or []):
                        continue
                else:
                    bot_id = path.parts[-3]
                    ct, chat_id = path.parts[-2], path.stem
                    sk = session_key(bot_id, ct, chat_id)
                    if bot and bot_id != bot:
                        continue
                if chat_type and ct != chat_type:
                    continue
                idx = self._read_file_index(path, need_rows=False)
                if not idx or not idx.row_count:
                    continue
                views.append((path_str, sk, bot_id, ct, chat_id, merged))

            matching: set[str] = set()
            persisted: set[str] = set()
            have_index = False
            store = self._store
            if store is not None:
                try:
                    matching, persisted = store.search_files(ql)
                    have_index = True
                except CacheStoreError:
                    self._invalidate_cache_store()

            candidates: list[tuple[str, str, str, str, str, bool]] = []
            for path_str, sk, bot_id, ct, chat_id, merged in views:
                idx = self._file_cache.get(path_str)
                if idx is None:
                    continue
                rel = self._rel(path_str)
                if self._is_uncommitted(path_str):
                    candidate = (not idx.loaded) or any(
                        ql in row["text"].lower() for row in idx.rows
                    )
                elif have_index and rel in persisted:
                    candidate = rel in matching
                else:
                    candidate = (not idx.loaded) or any(
                        ql in row["text"].lower() for row in idx.rows
                    )
                if candidate:
                    candidates.append((path_str, sk, bot_id, ct, chat_id, merged))

            out: list[dict[str, Any]] = []
            for path_str, sk, bot_id, ct, chat_id, merged in candidates:
                idx = self._read_file_index(Path(path_str), need_rows=False)
                if not idx or not idx.row_count:
                    continue
                loaded_idx: _FileIndex | None = idx if idx.loaded else None
                if idx.loaded:
                    rows = idx.rows
                elif self._is_uncommitted(path_str):
                    # 未提交/写盘中的路径不能读旧 SQLite 快照:
                    # 丢弃冷摘要后从当前 history 解析。
                    idx = self._read_file_index(Path(path_str))
                    if not idx or not idx.loaded:
                        continue
                    loaded_idx = idx
                    rows = idx.rows
                else:
                    # 冷文件: 只把已发布的行读出来, 不恢复消息 ID/引用索引;
                    # 没有缓存库(行已被淘汰)时只能重新解析这一个文件。
                    rows = self._peek_rows(path_str)
                    if rows is None:
                        idx = self._read_file_index(Path(path_str))
                        if not idx or not idx.loaded:
                            continue
                        loaded_idx = idx
                        rows = idx.rows
                if merged:
                    rows = self._merged_dedup(rows)
                    index_of = {id(row): i for i, row in enumerate(rows)}
                for i, row in enumerate(rows):
                    if row["text"].lower().find(ql) < 0:
                        continue
                    info = info_map.get(sk) or {}
                    out.append({
                        "session_key": sk,
                        "display_name": info.get("display_name", chat_id),
                        "bot_id": bot_id,
                        "chat_type": ct,
                        "chat_id": chat_id,
                        "index": index_of[id(row)] if merged else i,
                        "kind": row["kind"],
                        "speaker": row["nick"] if row["kind"] == "user" else "",
                        "content": row["text"],
                        "timestamp": row["time"],
                        "time_str": format_ts(row["time"]),
                        "message_id": row["mid"],
                        "fingerprint": self._row_identity(sk, row),
                    })
                if loaded_idx is not None:
                    self._release_if_oversized_locked(path_str, loaded_idx)
        out.sort(key=lambda x: x["timestamp"], reverse=True)
        return out[: max(1, int(limit))]

    # ── VLM 图片概括 ─────────────────────────────────────────

    def vlm_caption(self, image_url: str) -> str | None:
        """图片 URL → VLM 概括(mohobot ImageCache 的缓存文件, mtime 失效)。"""
        if not image_url:
            return None
        path = self.data_dir / "cache" / "image_cache_map.json"
        if not path.exists():
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        if self._imgmap_cache is None or self._imgmap_cache[0] != mtime:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            self._imgmap_cache = (mtime, data if isinstance(data, dict) else {})
        item = self._imgmap_cache[1].get(image_url)
        if isinstance(item, dict):
            desc = str(item.get("description") or "").strip()
            return desc or None
        return None

    # ── 会话明细组装 / 分页 ──────────────────────────────────

    def _row_identity(self, sk: str, row: dict[str, Any]) -> str:
        """单行审核身份(message_id 优先, 无 mid 回退内容指纹)。"""
        return entry_identity(
            row["mid"],
            content_fingerprint(sk, row["kind"], row["time"], row["text"]),
        )

    def _distinct_rows(self, sk: str) -> list[tuple[dict[str, Any], str]]:
        """会话去重后的 (行, 身份) 列表 — 明细页与 enrich 共用的稳定顺序。"""
        out: list[tuple[dict[str, Any], str]] = []
        seen: set[str] = set()
        for row in self.filtered_rows(sk):
            identity = self._row_identity(sk, row)
            if identity in seen:
                continue  # 同一消息重复推送时只保留第一条
            seen.add(identity)
            out.append((row, identity))
        return out

    def _row_status(
        self, row: dict[str, Any], identity: str,
        statuses: dict[str, dict[str, Any]],
    ) -> str:
        st = statuses.get(identity)
        if st:
            return st["status"]
        if row["kind"] == "user" and row["uid"] in self._exempt_uids:
            return "exempt"  # 管理员免检: 未判定时淡显保留上下文
        return "unreviewed"

    def _enrich_row(
        self, row: dict[str, Any], identity: str,
        statuses: dict[str, dict[str, Any]],
        abnormal_map: dict[str, dict[str, Any]],
        nicknames: dict[str, str],
    ) -> dict[str, Any]:
        """单行 → 前端展示结构(与旧 enrich_entries 字段完全一致)。"""
        kind = row["kind"]
        mid = row["mid"]
        ts = row["time"]
        st = statuses.get(identity)
        abnormal = abnormal_map.get(identity)
        bot_id = str(row.get("bot") or "")
        status = self._row_status(row, identity, statuses)
        return {
            "fingerprint": identity,
            "role": "assistant" if kind == "assistant" else (row["uid"] or "user"),
            "kind": kind,
            "speaker": row["nick"] if kind == "user" else "",
            "user_id": row["uid"],
            "content": row["text"],
            "timestamp": ts,
            "time_str": format_ts(ts),
            "message_id": mid,
            "image_url": row["image_url"],
            "vlm": self.vlm_caption(row["image_url"]) if row["image_url"] else None,
            "status": status,
            "reviewer": (st or {}).get("reviewer", ""),
            "reviewed_at": (st or {}).get("reviewed_at"),
            "bot_id": bot_id,
            "bot_nickname": (nicknames.get(bot_id, bot_id)
                             if kind == "assistant" and bot_id else ""),
            "abnormal": (
                {"id": abnormal["id"], "tags": abnormal.get("tags", []),
                 "note": abnormal.get("note", "")}
                if abnormal else None
            ),
        }

    def enrich_entries(
        self, sk: str, statuses: dict[str, dict[str, Any]],
        abnormal_map: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """把会话的入审行组装为前端展示结构(身份 + 审核状态 + 图片/VLM)。

        群聊合并会话里, 每条 bot 发言附带 bot_id/bot_nickname(多 bot 混流)。
        全量组装仅用于小会话/兼容调用方; 明细分页请用 page_entries(issue #136)。
        """
        nicknames = self.bot_nicknames()
        return [
            self._enrich_row(row, identity, statuses, abnormal_map, nicknames)
            for row, identity in self._distinct_rows(sk)
        ]

    def page_entries(
        self, sk: str, statuses: dict[str, dict[str, Any]],
        abnormal_map: dict[str, dict[str, Any]],
        page: int = 0, page_size: int = 100,
    ) -> dict[str, Any] | None:
        """会话明细分页: 只 enrich 当前窗口, 不组装整会话(issue #136)。

        统计口径与旧实现一致(total/unreviewed/abnormal_count/abnormal_pages
        都基于整会话), page<=0 自动锚定第一条待审所在页, 无待审则最后一页。
        会话不存在或没有入审行时返回 None(与旧 404 语义一致)。
        """
        distinct = self._distinct_rows(sk)
        if not distinct:
            return None
        total = len(distinct)
        page_size = max(1, min(int(page_size or 100), 500))
        pages = max(1, (total + page_size - 1) // page_size)
        unreviewed = 0
        abnormal_count = 0
        first_pending: int | None = None
        abnormal_idx: list[int] = []
        for i, (row, identity) in enumerate(distinct):
            status = self._row_status(row, identity, statuses)
            if status == "unreviewed":
                unreviewed += 1
                if first_pending is None:
                    first_pending = i
            elif status == "abnormal":
                abnormal_count += 1
                abnormal_idx.append(i)
        if page <= 0:
            page = (first_pending // page_size + 1) if first_pending is not None else pages
        page = min(max(page, 1), pages)
        start = (page - 1) * page_size
        nicknames = self.bot_nicknames()
        window = [
            self._enrich_row(row, identity, statuses, abnormal_map, nicknames)
            for row, identity in distinct[start:start + page_size]
        ]
        return {
            "total": total,
            "unreviewed": unreviewed,
            "abnormal_count": abnormal_count,
            "abnormal_pages": sorted({i // page_size + 1 for i in abnormal_idx}),
            "page": page,
            "page_size": page_size,
            "pages": pages,
            "entries": window,
        }

    def unreviewed_fingerprints(
        self, sk: str, statuses: dict[str, dict[str, Any]],
    ) -> list[str]:
        """会话内全部待审身份(顺序与明细一致)。"""
        return [
            identity for row, identity in self._distinct_rows(sk)
            if self._row_status(row, identity, statuses) == "unreviewed"
        ]

    def unreviewed_count_session(
        self, sk: str, statuses: dict[str, dict[str, Any]],
    ) -> int:
        """单个会话的待审条数(判定后用, 无需重新 enrich 整会话)。"""
        return sum(
            1 for row, identity in self._distinct_rows(sk)
            if self._row_status(row, identity, statuses) == "unreviewed"
        )

    def entries_by_fingerprints(
        self, sk: str, statuses: dict[str, dict[str, Any]],
        abnormal_map: dict[str, dict[str, Any]], fingerprints: list[str],
    ) -> list[dict[str, Any]]:
        """只为指定指纹组装展示结构(异常判定写库只需命中的那几条)。"""
        wanted = set(fingerprints)
        if not wanted:
            return []
        nicknames = self.bot_nicknames()
        out: list[dict[str, Any]] = []
        for row, identity in self._distinct_rows(sk):
            if identity not in wanted:
                continue
            out.append(self._enrich_row(row, identity, statuses, abnormal_map, nicknames))
            wanted.discard(identity)
            if not wanted:
                break
        return out
