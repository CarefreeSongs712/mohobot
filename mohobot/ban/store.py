"""封禁数据存储 — 全局统一名单(所有 bot 共享), 存于 data/ban/。

结构(移植自 reneban, 去掉 server/云同步):
  ban_list.json    {session_key: [记录]}   会话禁用
  banall_list.json [记录]                  全局禁用
  pass_list.json   {session_key: [记录]}   会话临时解禁
  passall_list.json [记录]                 全局临时解禁
记录: {"uid": QQ号(str), "time": 到期时间戳(int, 0=永久), "reason": str}
session_key: "group:群号" / "private:QQ号"
优先级: pass > ban > pass-all > ban-all
"""

from __future__ import annotations

import asyncio
import copy
import time as _time
from pathlib import Path
from typing import Any

from loguru import logger

from mohobot.ban.models import UserDataList, UserDataModel
from mohobot.file_store import json_read, json_write_if_unchanged


class BanStore:
    """封禁名单存储 + 判断。多 bot 共享单例, 进程内缓存 60s。"""

    def __init__(self, data_dir: str | Path = "./data", cache_ttl: int = 60):
        self._dir = (Path(data_dir) / "ban").resolve(strict=False)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._cache_ttl = cache_ttl

        # 所有公共操作(读/写/清理)串行化:
        # 并发 upsert 改内存后 await 写盘时, 若另一协程触发缓存重载
        # (从旧磁盘读)并整体替换缓存引用, 前者的内存修改会被覆盖丢失。
        self._lock = asyncio.Lock()

        self.banlist_path = self._dir / "ban_list.json"
        self.banall_list_path = self._dir / "banall_list.json"
        self.passlist_path = self._dir / "pass_list.json"
        self.passall_list_path = self._dir / "passall_list.json"

        # 缓存: None 表示未加载
        self._ban_cache: dict[str, UserDataList] | None = None
        self._banall_cache: UserDataList | None = None
        self._pass_cache: dict[str, UserDataList] | None = None
        self._passall_cache: UserDataList | None = None
        self._cache_ts: float = 0.0
        # False means that the on-disk file is known to be malformed.  A bad
        # file is deliberately left in place for recovery and is never
        # overwritten by a later ban operation.
        self._file_health: dict[Path, bool] = {}
        self._file_errors: dict[Path, str] = {}
        self._trusted_files: set[Path] = set()
        self._file_signatures: dict[Path, tuple[int, int, int, int, int] | None] = {}

    # ── 读取/写入 ──────────────────────────────────────────────

    @staticmethod
    def _signature(path: Path) -> tuple[int, int, int, int, int] | None:
        """Return a cheap identity/version token; only ENOENT means missing."""
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _mark_invalid(self, path: Path, error: Exception | str) -> None:
        self._file_health[path] = False
        self._file_errors[path] = str(error)
        logger.error("封禁名单文件损坏或不可访问，保留原文件且暂不写回: {} ({})", path, error)

    def _mark_valid(self, path: Path) -> None:
        self._file_health[path] = True
        self._file_errors.pop(path, None)

    def _degraded(self, path: Path) -> bool:
        """Corrupt ban files fail closed unless an actual trusted snapshot exists."""
        attr = {
            self.banlist_path: self._ban_cache,
            self.banall_list_path: self._banall_cache,
            self.passlist_path: self._pass_cache,
            self.passall_list_path: self._passall_cache,
        }.get(path)
        return self._file_health.get(path, True) is False and (
            path not in self._trusted_files or attr is None
        )

    async def _read_json(self, path: Path) -> Any:
        try:
            if path.is_symlink():
                self._mark_invalid(path, "名单路径不能是符号链接")
                return None
            before = self._signature(path)
            if before is None:
                if path in self._trusted_files:
                    self._mark_invalid(path, "已验证的名单文件意外消失")
                    return None
                self._mark_valid(path)
                self._file_signatures[path] = None
                return None
            data = await json_read(path)
            after = self._signature(path)
        except Exception as exc:
            self._mark_invalid(path, exc)
            return None
        if before != after:
            self._mark_invalid(path, "读取期间文件被替换或修改")
            return None
        self._file_signatures[path] = after
        if data is None:
            self._mark_invalid(path, "文件为空")
            return None
        return data

    @staticmethod
    def _record(item: Any) -> UserDataModel:
        if not isinstance(item, dict):
            raise ValueError(f"记录不是对象: {type(item).__name__}")
        if "uid" not in item:
            raise ValueError("记录缺少 uid")
        uid = item["uid"]
        if isinstance(uid, bool) or not isinstance(uid, (int, str)) or not str(uid):
            raise ValueError("uid 不是有效的用户标识")
        if "time" in item and isinstance(item["time"], bool):
            raise ValueError("time 不能是 bool")
        if "time" in item and not isinstance(item["time"], (int, float, str)):
            raise ValueError("time 不是数字")
        if "time" in item:
            time_raw = item["time"]
            if isinstance(time_raw, float) and not time_raw.is_integer():
                raise ValueError("time 不是整数")
            try:
                time_value = int(time_raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("time 不是数字") from exc
        else:
            time_value = 0
        reason = item.get("reason", "无理由")
        if not isinstance(reason, str):
            raise ValueError("reason 不是字符串")
        return UserDataModel(uid=str(item["uid"]), time=time_value, reason=reason)

    async def _read_dict(self, path: Path) -> dict[str, UserDataList]:
        data = await self._read_json(path)
        if data is None:
            return {}
        if not isinstance(data, dict):
            self._mark_invalid(path, "顶层不是对象")
            return {}
        try:
            result: dict[str, UserDataList] = {}
            for key, value in data.items():
                if not isinstance(value, list):
                    raise ValueError(f"session {key!r} 不是数组")
                result[str(key)] = UserDataList([self._record(item) for item in value])
        except (TypeError, ValueError) as exc:
            self._mark_invalid(path, exc)
            return {}
        self._mark_valid(path)
        return result

    async def _read_list(self, path: Path) -> UserDataList:
        data = await self._read_json(path)
        if data is None:
            return UserDataList()
        if not isinstance(data, list):
            self._mark_invalid(path, "顶层不是数组")
            return UserDataList()
        try:
            result = UserDataList([self._record(item) for item in data])
        except (TypeError, ValueError) as exc:
            self._mark_invalid(path, exc)
            return UserDataList()
        self._mark_valid(path)
        return result

    async def _write_payload(self, path: Path, payload: Any) -> bool:
        if self._file_health.get(path, True) is False:
            logger.error("跳过覆盖损坏的封禁名单: {}", path)
            return False
        expected = self._file_signatures.get(path)
        try:
            signature = await json_write_if_unchanged(path, payload, expected)
        except Exception as exc:
            logger.error("写入封禁名单失败，保留原文件和当前可信缓存: {} ({})", path, exc)
            return False
        if signature is None:
            self._mark_invalid(path, "写入前磁盘版本与已校验版本不一致")
            return False
        self._file_signatures[path] = signature
        self._mark_valid(path)
        self._trusted_files.add(path)
        return True

    async def _write_dict(self, path: Path, data: dict[str, UserDataList]) -> bool:
        return await self._write_payload(path, {k: [dict(i) for i in v] for k, v in data.items()})

    async def _write_list(self, path: Path, data: UserDataList) -> bool:
        return await self._write_payload(path, [dict(i) for i in data])

    def _can_write(self, path: Path) -> bool:
        if self._file_health.get(path, True) is False:
            logger.error("拒绝修改损坏的封禁名单，请先修复文件: {}", path)
            return False
        return True

    @staticmethod
    def _prune_empty_sessions(cache: dict[str, UserDataList]) -> None:
        """删除空 session 键(delete/reset 后避免残留空列表)。"""
        for key in [k for k, v in cache.items() if not v]:
            del cache[key]

    async def _load_all(self) -> None:
        """加载全部 4 个名单；损坏文件保留最近可信缓存。"""
        ban_cache = await self._read_dict(self.banlist_path)
        if self._file_health.get(self.banlist_path, True):
            self._ban_cache = ban_cache
            if self._file_signatures.get(self.banlist_path) is not None:
                self._trusted_files.add(self.banlist_path)
            else:
                self._trusted_files.discard(self.banlist_path)
        elif self.banlist_path not in self._trusted_files:
            self._ban_cache = {}

        banall_cache = await self._read_list(self.banall_list_path)
        if self._file_health.get(self.banall_list_path, True):
            self._banall_cache = banall_cache
            if self._file_signatures.get(self.banall_list_path) is not None:
                self._trusted_files.add(self.banall_list_path)
            else:
                self._trusted_files.discard(self.banall_list_path)
        elif self.banall_list_path not in self._trusted_files:
            self._banall_cache = UserDataList()

        pass_cache = await self._read_dict(self.passlist_path)
        if self._file_health.get(self.passlist_path, True):
            self._pass_cache = pass_cache
            if self._file_signatures.get(self.passlist_path) is not None:
                self._trusted_files.add(self.passlist_path)
            else:
                self._trusted_files.discard(self.passlist_path)
        elif self.passlist_path not in self._trusted_files:
            self._pass_cache = {}

        passall_cache = await self._read_list(self.passall_list_path)
        if self._file_health.get(self.passall_list_path, True):
            self._passall_cache = passall_cache
            if self._file_signatures.get(self.passall_list_path) is not None:
                self._trusted_files.add(self.passall_list_path)
            else:
                self._trusted_files.discard(self.passall_list_path)
        elif self.passall_list_path not in self._trusted_files:
            self._passall_cache = UserDataList()

        self._cache_ts = _time.time()

    async def _ensure_cache(self) -> None:
        """缓存过期时重载(须持锁调用)。

        过期记录不在此清理(由 is_banned 惰性跳过, 语义不变);
        完整清理走 clear_banned(web 面板触发), 避免与并发修改竞态。
        """
        if (
            self._ban_cache is None
            or self._banall_cache is None
            or self._pass_cache is None
            or self._passall_cache is None
            or _time.time() - self._cache_ts > self._cache_ttl
        ):
            await self._load_all()

    # ── 判断 ───────────────────────────────────────────────────

    async def is_banned(self, session_key: str, uid: str) -> tuple[bool, str | None]:
        """判断用户是否被禁(过期记录视为未禁)。

        Returns: (是否被禁, 理由)
        优先级: pass(会话) > ban(会话) > pass-all(全局) > ban-all(全局)
        """
        async with self._lock:
            await self._ensure_cache()
            now = _time.time()
            uid = str(uid)

            def _active(item: UserDataModel) -> bool:
                return item.time == 0 or item.time > now

            # 解析失败的封禁名单没有可信快照时，全局安全降级为拦截；
            # pass 名单损坏则不提供任何解禁例外（若已有可信缓存则继续使用）。
            if self._degraded(self.banlist_path) or self._degraded(self.banall_list_path):
                return (True, "封禁名单损坏，已安全降级拦截")

            # pass(会话) — 解禁优先
            pass_list = (self._pass_cache or {}).get(session_key) or UserDataList()
            for item in pass_list:
                if item.uid == uid and _active(item):
                    return (False, item.reason)
            # ban(会话)
            ban_list = (self._ban_cache or {}).get(session_key) or UserDataList()
            for item in ban_list:
                if item.uid == uid and _active(item):
                    return (True, item.reason)
            # pass-all(全局)
            for item in self._passall_cache or UserDataList():
                if item.uid == uid and _active(item):
                    return (False, item.reason)
            # ban-all(全局)
            for item in self._banall_cache or UserDataList():
                if item.uid == uid and _active(item):
                    return (True, item.reason)
            return (False, None)

    # ── 操作 ───────────────────────────────────────────────────

    async def upsert(
        self,
        list_name: str,
        uid: str,
        *,
        session_key: str | None = None,
        time_val: int = 0,
        reason: str | None = None,
    ) -> bool:
        """写入/更新记录；写盘失败时不改变进程内可信缓存。"""
        async with self._lock:
            # 写操作必须先重新读取磁盘，不能仅依赖 60s TTL 内的健康状态；
            # 否则外部损坏可能被基于旧缓存的新写入覆盖，丢失恢复证据。
            await self._load_all()
            now = int(_time.time())
            expiry = 0 if time_val <= 0 else now + time_val
            record = UserDataModel(uid=uid, time=expiry, reason=reason or "无理由")

            if list_name == "ban":
                if not session_key or not self._can_write(self.banlist_path):
                    return False
                candidate = copy.deepcopy(self._ban_cache or {})
                lst = candidate.setdefault(session_key, UserDataList())
                old = lst.find_by_uid(uid)
                if old:
                    lst.update_user_full(uid, new_time=expiry, new_reason=record.reason)
                else:
                    lst.append(record)
                if not await self._write_dict(self.banlist_path, candidate):
                    return False
                self._ban_cache = candidate
            elif list_name == "ban-all":
                if not self._can_write(self.banall_list_path):
                    return False
                candidate = copy.deepcopy(self._banall_cache or UserDataList())
                old = candidate.find_by_uid(uid)
                if old:
                    candidate.update_user_full(uid, new_time=expiry, new_reason=record.reason)
                else:
                    candidate.append(record)
                if not await self._write_list(self.banall_list_path, candidate):
                    return False
                self._banall_cache = candidate
            elif list_name == "pass":
                if not session_key or not self._can_write(self.passlist_path):
                    return False
                candidate = copy.deepcopy(self._pass_cache or {})
                lst = candidate.setdefault(session_key, UserDataList())
                old = lst.find_by_uid(uid)
                if old:
                    lst.update_user_full(uid, new_time=expiry, new_reason=record.reason)
                else:
                    lst.append(record)
                if not await self._write_dict(self.passlist_path, candidate):
                    return False
                self._pass_cache = candidate
            elif list_name == "pass-all":
                if not self._can_write(self.passall_list_path):
                    return False
                candidate = copy.deepcopy(self._passall_cache or UserDataList())
                old = candidate.find_by_uid(uid)
                if old:
                    candidate.update_user_full(uid, new_time=expiry, new_reason=record.reason)
                else:
                    candidate.append(record)
                if not await self._write_list(self.passall_list_path, candidate):
                    return False
                self._passall_cache = candidate
            else:
                return False
            return True

    async def delete(
        self,
        list_name: str,
        uid: str,
        *,
        session_key: str | None = None,
        seconds: int = 0,
        reason: str | None = None,
    ) -> tuple[bool, str | None]:
        """删除/削减记录；写盘失败时不改变进程内可信缓存。"""
        async with self._lock:
            # 删除同样属于写操作，写前强制刷新以发现 TTL 窗口内的外部损坏。
            await self._load_all()
            uid = str(uid)

            if list_name == "ban":
                if not session_key:
                    return (False, "会话级操作需要 session_key")
                if not self._can_write(self.banlist_path):
                    return (False, "封禁名单文件损坏，请先修复文件")
                candidate = copy.deepcopy(self._ban_cache or {})
                lst = candidate.get(session_key)
                if not lst or lst.find_by_uid(uid) is None:
                    return (False, "未找到记录")
                if seconds > 0 and not lst.subtract_time_from_user(uid, seconds, reason):
                    return (False, "永久限制不支持削减, 请用 /dec-ban 不带时间直接删除")
                if seconds == 0:
                    lst.remove_by_uid(uid)
                self._prune_empty_sessions(candidate)
                if not await self._write_dict(self.banlist_path, candidate):
                    return (False, "封禁名单写入失败")
                self._ban_cache = candidate
            elif list_name == "ban-all":
                if not self._can_write(self.banall_list_path):
                    return (False, "封禁名单文件损坏，请先修复文件")
                candidate = copy.deepcopy(self._banall_cache or UserDataList())
                if candidate.find_by_uid(uid) is None:
                    return (False, "未找到记录")
                if seconds > 0 and not candidate.subtract_time_from_user(uid, seconds, reason):
                    return (False, "永久限制不支持削减, 请用 /dec-ban-all 不带时间直接删除")
                if seconds == 0:
                    candidate.remove_by_uid(uid)
                if not await self._write_list(self.banall_list_path, candidate):
                    return (False, "封禁名单写入失败")
                self._banall_cache = candidate
            elif list_name == "pass":
                if not session_key:
                    return (False, "会话级操作需要 session_key")
                if not self._can_write(self.passlist_path):
                    return (False, "解禁名单文件损坏，请先修复文件")
                candidate = copy.deepcopy(self._pass_cache or {})
                lst = candidate.get(session_key)
                if not lst or lst.find_by_uid(uid) is None:
                    return (False, "未找到记录")
                if seconds > 0 and not lst.subtract_time_from_user(uid, seconds, reason):
                    return (False, "永久解禁不支持削减, 请用 /dec-pass 不带时间直接删除")
                if seconds == 0:
                    lst.remove_by_uid(uid)
                self._prune_empty_sessions(candidate)
                if not await self._write_dict(self.passlist_path, candidate):
                    return (False, "解禁名单写入失败")
                self._pass_cache = candidate
            elif list_name == "pass-all":
                if not self._can_write(self.passall_list_path):
                    return (False, "解禁名单文件损坏，请先修复文件")
                candidate = copy.deepcopy(self._passall_cache or UserDataList())
                if candidate.find_by_uid(uid) is None:
                    return (False, "未找到记录")
                if seconds > 0 and not candidate.subtract_time_from_user(uid, seconds, reason):
                    return (False, "永久解禁不支持削减, 请用 /dec-pass-all 不带时间直接删除")
                if seconds == 0:
                    candidate.remove_by_uid(uid)
                if not await self._write_list(self.passall_list_path, candidate):
                    return (False, "解禁名单写入失败")
                self._passall_cache = candidate
            else:
                return (False, "unknown list")
            return (True, None)

    async def reset_user(self, uid: str) -> bool:
        """Clear the user's records only when all four lists remain writable."""
        async with self._lock:
            await self._load_all()
            uid = str(uid)
            paths = (
                self.banlist_path,
                self.passlist_path,
                self.banall_list_path,
                self.passall_list_path,
            )
            failed = [path.name for path in paths if not self._can_write(path)]
            if failed:
                logger.error("reset_user 因名单不可写而未执行: {}", failed)
                return False

            candidates: dict[Path, Any] = {}
            for path, attr in (
                (self.banlist_path, "_ban_cache"),
                (self.passlist_path, "_pass_cache"),
            ):
                candidate = copy.deepcopy(getattr(self, attr) or {})
                for lst in candidate.values():
                    lst.remove_by_uid(uid)
                self._prune_empty_sessions(candidate)
                candidates[path] = candidate
            for path, attr in (
                (self.banall_list_path, "_banall_cache"),
                (self.passall_list_path, "_passall_cache"),
            ):
                candidate = copy.deepcopy(getattr(self, attr) or UserDataList())
                candidate.remove_by_uid(uid)
                candidates[path] = candidate

            ordered = (
                (self.passlist_path, "_pass_cache", self._write_dict),
                (self.passall_list_path, "_passall_cache", self._write_list),
                (self.banlist_path, "_ban_cache", self._write_dict),
                (self.banall_list_path, "_banall_cache", self._write_list),
            )
            originals = {
                self.banlist_path: copy.deepcopy(self._ban_cache or {}),
                self.passlist_path: copy.deepcopy(self._pass_cache or {}),
                self.banall_list_path: copy.deepcopy(self._banall_cache or UserDataList()),
                self.passall_list_path: copy.deepcopy(self._passall_cache or UserDataList()),
            }
            completed: list[tuple[Path, str, Any]] = []
            for path, attr, writer in ordered:
                if not await writer(path, candidates[path]):
                    rollback_failed = []
                    for done_path, done_attr, done_writer in reversed(completed):
                        if await done_writer(done_path, originals[done_path]):
                            setattr(self, done_attr, originals[done_path])
                        else:
                            rollback_failed.append(done_path.name)
                            self._mark_invalid(done_path, "重置补偿回滚失败")
                            self._trusted_files.discard(done_path)
                    if rollback_failed:
                        logger.critical(
                            "reset_user 写入失败且补偿回滚不完整，相关名单进入安全降级: {}",
                            rollback_failed,
                        )
                        self._cache_ts = 0
                    return False
                setattr(self, attr, candidates[path])
                completed.append((path, attr, writer))
            return True

    # ── 清理 ───────────────────────────────────────────────────

    def _accept_missing_files(self) -> None:
        for path in (
            self.banlist_path,
            self.banall_list_path,
            self.passlist_path,
            self.passall_list_path,
        ):
            if not path.exists():
                self._mark_valid(path)
                self._file_signatures[path] = None
                self._trusted_files.discard(path)

    async def _clear_banned_locked(self, *, allow_missing_files: bool = False) -> bool:
        if allow_missing_files:
            self._accept_missing_files()
        if not await self._clear_expired():
            self._cache_ts = 0
            return False
        if not await self._clear_redundant():
            self._cache_ts = 0
            return False
        await self._load_all()
        return True

    async def clear_banned(self, *, allow_missing_files: bool = False) -> bool:
        """清除过期与冗余记录；显式外部删除后可将缺失名单视为空文件。"""
        async with self._lock:
            return await self._clear_banned_locked(allow_missing_files=allow_missing_files)

    async def synchronize_external_update(
        self, operation: Any, *, allow_missing_files: bool = False,
    ) -> tuple[Any, bool]:
        """Serialize an external file update with ban operations and refresh caches."""
        async with self._lock:
            try:
                result = await operation()
            except BaseException:
                if allow_missing_files:
                    try:
                        await self._clear_banned_locked(allow_missing_files=True)
                    except Exception as exc:
                        logger.error("外部封禁数据更新失败后刷新缓存也失败: {}", exc)
                raise
            refreshed = await self._clear_banned_locked(allow_missing_files=allow_missing_files)
            return result, refreshed

    async def _clear_expired(self) -> bool:
        """清除已过期(非永久)的记录，失败时不继续清理解禁名单。"""
        now = _time.time()
        ban_cache = await self._read_dict(self.banlist_path)
        pass_cache = await self._read_dict(self.passlist_path)
        banall = await self._read_list(self.banall_list_path)
        passall = await self._read_list(self.passall_list_path)
        paths = (
            self.banlist_path,
            self.banall_list_path,
            self.passlist_path,
            self.passall_list_path,
        )
        if any(self._file_health.get(path, True) is False for path in paths):
            logger.error("封禁名单存在损坏文件，跳过过期记录清理")
            return False

        def keep_active(items: UserDataList) -> UserDataList:
            return UserDataList(item for item in items if item.time == 0 or item.time > now)

        ban_changed = False
        for key in list(ban_cache):
            kept = keep_active(ban_cache[key])
            ban_changed |= len(kept) != len(ban_cache[key])
            if kept:
                ban_cache[key] = kept
            else:
                del ban_cache[key]
        pass_changed = False
        for key in list(pass_cache):
            kept = keep_active(pass_cache[key])
            pass_changed |= len(kept) != len(pass_cache[key])
            if kept:
                pass_cache[key] = kept
            else:
                del pass_cache[key]
        banall_kept = keep_active(banall)
        passall_kept = keep_active(passall)

        # Persist ban-side expiry removal before touching pass exceptions.
        if ban_changed and not await self._write_dict(self.banlist_path, ban_cache):
            return False
        if len(banall_kept) != len(banall) and not await self._write_list(
            self.banall_list_path, banall_kept
        ):
            return False
        if pass_changed and not await self._write_dict(self.passlist_path, pass_cache):
            return False
        if len(passall_kept) != len(passall) and not await self._write_list(
            self.passall_list_path, passall_kept
        ):
            return False
        return True

    async def _clear_redundant(self) -> bool:
        """清理冗余: pass 覆盖 ban(按时间), 无 ban 对应的 pass 移除。

        任一名单无法解析时跳过整个重建，避免把未知的损坏名单当作空名单，
        从而误删其它仍健康名单中的记录。
        """
        banall = await self._read_list(self.banall_list_path)
        passall = await self._read_list(self.passall_list_path)
        ban_cache = await self._read_dict(self.banlist_path)
        pass_cache = await self._read_dict(self.passlist_path)
        paths = (
            self.banall_list_path,
            self.passall_list_path,
            self.banlist_path,
            self.passlist_path,
        )
        if any(self._file_health.get(path, True) is False for path in paths):
            logger.error("封禁名单存在损坏文件，跳过冗余清理以保留健康名单")
            return False

        # 1. pass_all 覆盖 ban_all
        passall_time = {i.uid: i.time for i in passall}
        banall = UserDataList([
            item for item in banall
            if item.uid not in passall_time
            or (passall_time[item.uid] < item.time and passall_time[item.uid] != 0)
            or (item.time == 0 and passall_time[item.uid] != 0)
        ])

        # 2. pass 覆盖 ban(会话级)
        for session in list(ban_cache.keys()):
            pass_list = pass_cache.get(session, UserDataList())
            pass_time = {i.uid: i.time for i in pass_list}
            ban_cache[session] = UserDataList([
                item for item in ban_cache[session]
                if item.uid not in pass_time
                or (pass_time[item.uid] < item.time and pass_time[item.uid] != 0)
                or (item.time == 0 and pass_time[item.uid] != 0)
            ])
            if not ban_cache[session]:
                del ban_cache[session]

        # 3. 清理冗余 pass: 只保留有对应 ban/ban-all 的 uid
        banall_uids = {i.uid for i in banall}
        combined = set(banall_uids)
        for lst in ban_cache.values():
            combined.update(i.uid for i in lst)
        passall = UserDataList([i for i in passall if i.uid in combined])
        for session in list(pass_cache.keys()):
            kept = UserDataList([i for i in pass_cache[session] if i.uid in combined])
            if kept:
                pass_cache[session] = kept
            else:
                del pass_cache[session]

        if not await self._write_dict(self.banlist_path, ban_cache):
            return False
        if not await self._write_list(self.banall_list_path, banall):
            return False
        if not await self._write_dict(self.passlist_path, pass_cache):
            return False
        if not await self._write_list(self.passall_list_path, passall):
            return False
        return True

    # ── 面板数据 ───────────────────────────────────────────────

    async def get_all(self) -> dict[str, Any]:
        """导出全部名单(web 面板展示用)。"""
        async with self._lock:
            await self._ensure_cache()
            paths = {
                "ban_list.json": self.banlist_path,
                "banall_list.json": self.banall_list_path,
                "pass_list.json": self.passlist_path,
                "passall_list.json": self.passall_list_path,
            }
            return {
                "ban": {k: [dict(i) for i in v] for k, v in (self._ban_cache or {}).items()},
                "ban_all": [dict(i) for i in (self._banall_cache or UserDataList())],
                "pass": {k: [dict(i) for i in v] for k, v in (self._pass_cache or {}).items()},
                "pass_all": [dict(i) for i in (self._passall_cache or UserDataList())],
                "file_status": {
                    name: {
                        "healthy": self._file_health.get(path, True),
                        "degraded": self._degraded(path),
                        "trusted_snapshot": path in self._trusted_files,
                        "error": "文件读取或校验失败" if not self._file_health.get(path, True) else None,
                    }
                    for name, path in paths.items()
                },
            }

    def session_key_for(self, chat_type: str, chat_id: str | int) -> str:
        """构造会话 key: group:群号 / private:QQ号。"""
        return f"{chat_type}:{chat_id}"
