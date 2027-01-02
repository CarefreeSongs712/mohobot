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
import os
import tempfile
import time as _time
import weakref
from pathlib import Path
from typing import Any

from loguru import logger

from mohobot.ban.models import UserDataList, UserDataModel
from mohobot.file_store import (
    JsonWriteCompensatedError, JsonWriteRollbackError, _get_lock, _json_file_signature,
    _replace_with_permission_retry, json_read, json_write_if_unchanged,
)


_store_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _store_lock(path: Path) -> asyncio.Lock:
    """Share each BanStore directory lock among same-loop store instances."""
    loop = asyncio.get_running_loop()
    locks = _store_locks.setdefault(loop, {})
    lock = locks.get(path)
    if lock is None:
        lock = asyncio.Lock()
        locks[path] = lock
    return lock


class BanStore:
    """封禁名单存储 + 判断。多 bot 共享单例, 进程内缓存 60s。"""

    def __init__(self, data_dir: str | Path = "./data", cache_ttl: int = 60):
        self._dir = (Path(data_dir) / "ban").resolve(strict=False)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._cache_ttl = cache_ttl

        # 所有公共操作(读/写/清理)串行化:
        # 并发 upsert 改内存后 await 写盘时, 若另一协程触发缓存重载
        # (从旧磁盘读)并整体替换缓存引用, 前者的内存修改会被覆盖丢失。
        self.banlist_path = self._dir / "ban_list.json"
        self.banall_list_path = self._dir / "banall_list.json"
        self.passlist_path = self._dir / "pass_list.json"
        self.passall_list_path = self._dir / "passall_list.json"
        self._lock: asyncio.Lock | None = None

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
        self._file_signatures: dict[Path, tuple[Any, ...] | None] = {}
        # The journal lives beside ban/ so whole-directory restore cannot erase it.
        self._legacy_degraded_marker = self._dir / ".transaction-degraded"
        self._legacy_transaction_marker_temp = self._dir / ".transaction-degraded.tmp"
        self._degraded_marker = self._dir.parent / ".ban-transaction-state"
        self._transaction_marker_temp = self._dir.parent / ".ban-transaction-state.tmp"
        self._active_marker = self._dir.parent / ".ban-transaction-active"
        self._transaction_degraded = self._marker_requires_fail_closed()
        self._transaction_active = False
        self._transaction_touched: set[Path] = set()

    @staticmethod
    def _marker_exists(path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def _marker_state(self) -> str | None:
        if self._degraded_marker.is_symlink():
            return "unknown"
        if not self._degraded_marker.exists():
            return None
        try:
            lines = self._degraded_marker.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return "unknown"
        states = [line.partition("=")[2] for line in lines if line.startswith("state=")]
        if len(states) != 1 or states[0] not in {"active", "healthy"}:
            return "unknown"
        return states[0]

    def _marker_requires_fail_closed(self) -> bool:
        if any(self._marker_exists(path) for path in (
            self._legacy_degraded_marker,
            self._legacy_transaction_marker_temp,
            self._transaction_marker_temp,
            self._active_marker,
        )):
            return True
        if any(self._active_marker.parent.glob(".ban-transaction-active-*.tmp")):
            return True
        if any(self._active_marker.parent.glob(".ban-transaction-state-*.tmp")):
            return True
        return self._marker_state() not in (None, "healthy")

    def _marker_blocks_access(self) -> bool:
        return self._marker_requires_fail_closed()

    def _write_active_marker(self) -> bool:
        """Persist an independent intent marker before changing any ban file.

        The marker is intentionally separate from the state record: a failed
        healthy-record replace/fsync cannot overwrite the only durable active
        evidence and make a partial transaction look healthy after restart.
        """
        marker_fd = -1
        marker_path: Path | None = None
        try:
            marker_fd, marker_name = tempfile.mkstemp(
                prefix=".ban-transaction-active-", suffix=".tmp", dir=self._active_marker.parent,
            )
            marker_path = Path(marker_name)
            with os.fdopen(marker_fd, "w", encoding="utf-8") as marker:
                marker_fd = -1
                marker.write("state=active\n")
                marker.flush()
                os.fsync(marker.fileno())
            _replace_with_permission_retry(marker_path, self._active_marker)
            marker_path = None
            self._fsync_directory(self._active_marker.parent)
            return True
        except OSError as exc:
            logger.critical("封禁事务活动标记写入失败: {}", exc)
            return False
        finally:
            if marker_fd >= 0:
                try:
                    os.close(marker_fd)
                except OSError as cleanup_error:
                    logger.warning("封禁活动临时标记句柄关闭失败: {}", cleanup_error)
            if marker_path is not None:
                try:
                    marker_path.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    logger.warning("封禁活动临时标记清理失败: {} ({})", marker_path, cleanup_error)

    def _clear_active_marker(self) -> bool:
        try:
            self._active_marker.unlink(missing_ok=True)
        except OSError as exc:
            logger.critical("封禁事务活动标记清除失败: {}", exc)
            return False
        try:
            self._fsync_directory(self._active_marker.parent)
        except OSError as exc:
            # The healthy record and new data are already durable. After unlink,
            # rollback is unsafe: a restart could observe healthy without intent.
            # If the unlink is lost on crash, the old marker fails closed instead.
            logger.warning("封禁事务已提交，但断电后活动标记可能恢复: {}", exc)
        return True

    def _fsync_directory(self, directory: Path | None = None) -> None:
        if os.name == "nt":
            return
        directory_fd = os.open(directory or self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _fsync_tree(self, root: Path) -> None:
        """Durably flush restored files before marking the journal healthy."""
        directories = [root]
        for path in root.rglob("*"):
            if path.is_symlink():
                continue
            if path.is_dir():
                directories.append(path)
            elif path.is_file():
                flags = os.O_RDWR if os.name == "nt" else os.O_RDONLY
                fd = os.open(path, flags)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            self._fsync_directory(directory)

    @property
    def _lock(self) -> asyncio.Lock:
        # Test clients and startup wiring may construct the store outside a
        # running loop. Create the process-local shared lock on first use.
        loop = asyncio.get_running_loop()
        lock_state = getattr(self, "_BanStore__lock", None)
        if lock_state is None or lock_state[0] is not loop:
            lock_state = (loop, _store_lock(self._dir))
            self.__lock = lock_state
        return lock_state[1]

    @_lock.setter
    def _lock(self, value: asyncio.Lock | None) -> None:
        self.__lock = None if value is None else (asyncio.get_running_loop(), value)

    # ── 读取/写入 ──────────────────────────────────────────────

    @staticmethod
    def _signature(path: Path) -> tuple[Any, ...] | None:
        """Return the shared metadata+content version token."""
        return _json_file_signature(path)

    def _mark_invalid(self, path: Path, error: Exception | str) -> None:
        self._file_health[path] = False
        self._file_errors[path] = str(error)
        logger.error("封禁名单文件损坏或不可访问，保留原文件且暂不写回: {} ({})", path, error)

    def _write_marker_state(
        self, state: str, paths: list[Path], detail: Exception | str,
    ) -> bool:
        """Atomically persist the journal; only a durable healthy state opens access."""
        payload = f"state={state}\nfiles={','.join(path.name for path in paths)}\ndetail={detail}\n"
        marker_path: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=".ban-transaction-state-", suffix=".tmp",
                dir=self._degraded_marker.parent,
            )
            marker_path = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as marker:
                marker.write(payload)
                marker.flush()
                os.fsync(marker.fileno())
            _replace_with_permission_retry(marker_path, self._degraded_marker)
            marker_path = None
            self._fsync_directory(self._degraded_marker.parent)
            return True
        except OSError as exc:
            logger.critical("封禁事务标记写入失败: {}", exc)
            return False
        finally:
            if marker_path is not None:
                try:
                    marker_path.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    logger.warning("封禁事务临时标记清理失败: {} ({})", marker_path, cleanup_error)

    def _begin_transaction(self, paths: list[Path]) -> bool:
        if self._transaction_active:
            return True
        if self._transaction_degraded or self._marker_blocks_access():
            self._transaction_degraded = True
            logger.error("封禁名单处于事务降级状态，拒绝写入: {}", self._degraded_marker)
            return False
        if not self._write_active_marker():
            self._transaction_degraded = True
            return False
        if not self._write_marker_state("active", paths, "transaction in progress"):
            self._transaction_degraded = True
            return False
        self._transaction_touched.clear()
        self._transaction_active = True
        return True

    def _clear_orphan_marker_temps(self) -> bool:
        """Clear only transaction temp files while holding the store lock."""
        parent = self._active_marker.parent
        patterns = (
            ".ban-transaction-active-*.tmp",
            ".ban-transaction-state-*.tmp",
        )
        try:
            candidates = [parent / ".ban-transaction-state.tmp"]
            for pattern in patterns:
                candidates.extend(parent.glob(pattern))
            for path in candidates:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.critical("无法清理封禁事务孤儿临时标记 {}: {}", path, exc)
                    return False
            self._fsync_directory(parent)
            return True
        except OSError as exc:
            logger.critical("无法同步封禁事务孤儿标记清理: {}", exc)
            return False

    def _begin_restore_transaction(self, paths: list[Path]) -> bool:
        """Validated backup restore is the only operation allowed to repair a sticky marker."""
        if self._transaction_active:
            return False
        # Establish durable fail-closed intent before removing any orphan evidence.
        if not self._write_active_marker():
            self._transaction_degraded = True
            return False
        if not self._clear_orphan_marker_temps():
            self._transaction_degraded = True
            return False
        if not self._write_marker_state("active", paths, "validated backup restore in progress"):
            self._transaction_degraded = True
            return False
        self._transaction_degraded = True
        self._transaction_active = True
        self._transaction_touched.clear()
        return True

    def _write_degraded_marker(self, paths: list[Path], error: Exception | str) -> bool:
        # Keep the durable active marker after an uncertain rollback.
        self._transaction_active = False
        self._transaction_degraded = True
        for path in paths:
            self._mark_invalid(path, "多文件事务补偿失败，需要人工检查")
            self._trusted_files.discard(path)
        logger.critical("封禁名单补偿失败，保留事务标记: {}", error)
        return self._marker_exists(self._degraded_marker) or self._marker_exists(
            self._transaction_marker_temp
        )

    def _finish_transaction(self, paths: list[Path]) -> bool:
        if not self._write_marker_state("healthy", paths, "transaction completed"):
            self._transaction_degraded = True
            self._transaction_active = False
            return False
        # Keep the independent intent marker until the healthy state is
        # durable.  Failure to remove it remains fail-closed on restart.
        if not self._clear_active_marker():
            self._transaction_degraded = True
            self._transaction_active = False
            return False
        self._transaction_active = False
        self._transaction_degraded = False
        self._transaction_touched.clear()
        if self._marker_blocks_access():
            self._transaction_degraded = True
            logger.critical("封禁事务收尾后仍检测到未清除的事务标记: {}", self._dir)
            return False
        return True

    def _clear_degraded_marker(self) -> bool:
        # A validated restore has replaced and fsynced ban/. Remove legacy
        # in-directory markers, then atomically publish healthy outside that tree.
        try:
            self._legacy_degraded_marker.unlink(missing_ok=True)
            self._legacy_transaction_marker_temp.unlink(missing_ok=True)
            self._fsync_directory(self._dir)
        except OSError as exc:
            self._transaction_degraded = True
            logger.critical("封禁事务标记修复前同步失败: {}", exc)
            return False
        return self._finish_transaction(
            [self.banlist_path, self.banall_list_path, self.passlist_path, self.passall_list_path]
        )

    def _mark_valid(self, path: Path) -> None:
        self._file_health[path] = True
        self._file_errors.pop(path, None)

    def _degraded(self, path: Path) -> bool:
        """Corrupt ban files fail closed unless an actual trusted snapshot exists."""
        if self._marker_blocks_access() and not self._transaction_active:
            self._transaction_degraded = True
        if self._transaction_degraded and not self._transaction_active:
            return True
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
        owns_transaction = not self._transaction_active
        if owns_transaction and not self._begin_transaction([path]):
            return False
        expected = self._file_signatures.get(path)
        try:
            signature = await json_write_if_unchanged(path, payload, expected)
        except asyncio.CancelledError as exc:
            try:
                unchanged = self._signature(path) == expected and not path.is_symlink()
            except OSError:
                unchanged = False
            if owns_transaction:
                if unchanged:
                    if not self._finish_transaction([path]):
                        self._write_degraded_marker(
                            [path], f"取消写入后事务标记无法安全收尾: {exc}"
                        )
                else:
                    self._write_degraded_marker(
                        [path], f"取消写入后磁盘状态不确定: {exc}"
                    )
            raise
        except Exception as exc:
            logger.error("写入封禁名单失败，保留原文件和当前可信缓存: {} ({})", path, exc)
            if isinstance(exc, JsonWriteRollbackError):
                self._write_degraded_marker(
                    [path], f"conditional write rollback was not durable: {exc}"
                )
            elif isinstance(exc, JsonWriteCompensatedError):
                # Compensation used atomic replacement, so the restored file
                # has a new inode/signature even though its contents are old.
                self._file_signatures[path] = self._signature(path)
                self._mark_valid(path)
                if self._file_signatures[path] is None:
                    self._trusted_files.discard(path)
                else:
                    self._trusted_files.add(path)
            else:
                try:
                    disk_changed = self._signature(path) != expected
                except OSError:
                    disk_changed = True
                if disk_changed:
                    # The durable marker was written before this mutation.
                    self._write_degraded_marker(
                        [path], f"conditional write failed after disk version changed: {exc}"
                    )
            if owns_transaction and not self._transaction_degraded:
                self._finish_transaction([path])
            return False
        if signature is None:
            self._mark_invalid(path, "写入前磁盘版本与已校验版本不一致")
            if owns_transaction:
                self._finish_transaction([path])
            return False
        self._file_signatures[path] = signature
        self._mark_valid(path)
        self._trusted_files.add(path)
        self._transaction_touched.add(path)
        if owns_transaction and not self._finish_transaction([path]):
            return False
        return True

    async def _write_dict(self, path: Path, data: dict[str, UserDataList]) -> bool:
        return await self._write_payload(path, {k: [dict(i) for i in v] for k, v in data.items()})

    async def _write_list(self, path: Path, data: UserDataList) -> bool:
        return await self._write_payload(path, [dict(i) for i in data])

    def _can_write(self, path: Path) -> bool:
        if not self._transaction_active and (
            self._transaction_degraded or self._marker_blocks_access()
        ):
            self._transaction_degraded = True
            logger.error("封禁名单处于事务降级状态，请先人工修复: {}", self._degraded_marker)
            return False
        if self._file_health.get(path, True) is False:
            logger.error("拒绝修改损坏的封禁名单，请先修复文件: {}", path)
            return False
        return True

    async def _await_rollback(self, operation: Any) -> Any:
        """Finish rollback despite repeated cancellation of the caller."""
        current = asyncio.current_task()
        task = asyncio.create_task(operation())
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if current is not None:
                    current.uncancel()
        return task.result()

    async def _unlink_if_unchanged(
        self, path: Path, expected_signature: tuple[Any, ...] | None,
    ) -> bool:
        """Delete a transaction-created file only while its version is unchanged."""
        lock = _get_lock(str(path.absolute()))
        async with lock:
            if path.is_symlink() or self._signature(path) != expected_signature:
                return False
            if expected_signature is not None:
                path.unlink()
                self._fsync_directory(path.parent)
            self._file_signatures[path] = None
            self._mark_valid(path)
            self._trusted_files.discard(path)
            return True

    async def _write_many(
        self,
        operations: list[tuple[Path, str, Any, Any]],
        originals: dict[Path, Any],
        present: dict[Path, bool],
    ) -> bool:
        """Commit multiple list files with a durable marker and compensation."""
        if not operations:
            return True
        owns_transaction = not self._transaction_active
        if owns_transaction and not self._begin_transaction(
            [path for path, _, _, _ in operations]
        ):
            return False
        attempted: list[tuple[Path, str, Any]] = []
        created_signatures: dict[Path, tuple[Any, ...]] = {}
        try:
            for path, attr, writer, value in operations:
                attempted.append((path, attr, writer))
                if not await writer(path, value):
                    if not self._transaction_degraded:
                        # A normal False is a pre-commit refusal (for example a
                        # signature mismatch). A write/rollback error marks the
                        # store sticky-degraded and leaves the active journal;
                        # never overwrite that journal with a healthy commit.
                        attempted.pop()
                    raise OSError(f"写入失败: {path.name}")
                if not present.get(path, True):
                    signature = self._file_signatures.get(path)
                    if signature is None:
                        raise OSError(f"新建文件写入后无法确认版本: {path.name}")
                    created_signatures[path] = signature
        except BaseException as error:
            rollback_failed: list[str] = []

            async def rollback() -> None:
                for path, _attr, writer in reversed(attempted):
                    try:
                        if present.get(path, True):
                            ok = await writer(path, copy.deepcopy(originals[path]))
                        else:
                            ok = await self._unlink_if_unchanged(
                                path, created_signatures.get(path)
                            )
                        if not ok:
                            rollback_failed.append(path.name)
                    except Exception as rollback_error:
                        rollback_failed.append(path.name)
                        logger.error("封禁名单补偿失败({}): {}", path, rollback_error)

            try:
                await self._await_rollback(rollback)
            except Exception as rollback_error:
                rollback_failed.append("rollback")
                logger.error("封禁名单补偿任务异常: {}", rollback_error)

            for path, attr, _writer, _value in operations:
                if path in self._transaction_touched or path in {p for p, _, _ in attempted}:
                    setattr(self, attr, copy.deepcopy(originals[path]))
            self._cache_ts = 0
            if rollback_failed:
                self._write_degraded_marker(
                    [path for path, _, _ in attempted],
                    f"{error}; failed={rollback_failed}",
                )
            elif owns_transaction:
                self._finish_transaction([path for path, _, _, _ in operations])
            if isinstance(error, asyncio.CancelledError):
                raise
            return False

        for path, attr, _writer, value in operations:
            setattr(self, attr, value)
        if owns_transaction and not self._finish_transaction(
            [path for path, _, _, _ in operations]
        ):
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
            present = {path: path.exists() for path in paths}
            return await self._write_many(
                [(path, attr, writer, candidates[path]) for path, attr, writer in ordered],
                originals,
                present,
            )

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
        if not self._transaction_active and (
            self._transaction_degraded or self._marker_blocks_access()
        ):
            self._transaction_degraded = True
            logger.error("封禁名单处于事务降级状态，拒绝自动清理: {}", self._degraded_marker)
            return False
        if allow_missing_files:
            self._accept_missing_files()
        await self._load_all()
        paths = (
            self.banlist_path, self.banall_list_path,
            self.passlist_path, self.passall_list_path,
        )
        if any(self._file_health.get(path, True) is False for path in paths):
            logger.error("封禁名单存在损坏文件，跳过全部清理")
            return False

        now = _time.time()

        def keep_active(items: UserDataList) -> UserDataList:
            return UserDataList(item for item in items if item.time == 0 or item.time > now)

        ban_cache = copy.deepcopy(self._ban_cache or {})
        banall = copy.deepcopy(self._banall_cache or UserDataList())
        pass_cache = copy.deepcopy(self._pass_cache or {})
        passall = copy.deepcopy(self._passall_cache or UserDataList())
        originals = {
            self.banlist_path: copy.deepcopy(ban_cache),
            self.banall_list_path: copy.deepcopy(banall),
            self.passlist_path: copy.deepcopy(pass_cache),
            self.passall_list_path: copy.deepcopy(passall),
        }

        # Expiry and redundancy are calculated together, then persisted as one
        # marker-protected transaction. Never commit half of a cross-file cleanup.
        for cache in (ban_cache, pass_cache):
            for session in list(cache):
                cache[session] = keep_active(cache[session])
                if not cache[session]:
                    del cache[session]
        banall = keep_active(banall)
        passall = keep_active(passall)

        passall_time = {item.uid: item.time for item in passall}
        banall = UserDataList([
            item for item in banall
            if item.uid not in passall_time
            or (passall_time[item.uid] < item.time and passall_time[item.uid] != 0)
            or (item.time == 0 and passall_time[item.uid] != 0)
        ])
        for session in list(ban_cache):
            pass_time = {item.uid: item.time for item in pass_cache.get(session, UserDataList())}
            ban_cache[session] = UserDataList([
                item for item in ban_cache[session]
                if item.uid not in pass_time
                or (pass_time[item.uid] < item.time and pass_time[item.uid] != 0)
                or (item.time == 0 and pass_time[item.uid] != 0)
            ])
            if not ban_cache[session]:
                del ban_cache[session]
        combined = {item.uid for item in banall}
        for records in ban_cache.values():
            combined.update(item.uid for item in records)
        passall = UserDataList(item for item in passall if item.uid in combined)
        for session in list(pass_cache):
            pass_cache[session] = UserDataList(
                item for item in pass_cache[session] if item.uid in combined
            )
            if not pass_cache[session]:
                del pass_cache[session]

        candidates = {
            self.banlist_path: ban_cache,
            self.banall_list_path: banall,
            self.passlist_path: pass_cache,
            self.passall_list_path: passall,
        }
        writers = {
            self.banlist_path: ("_ban_cache", self._write_dict),
            self.banall_list_path: ("_banall_cache", self._write_list),
            self.passlist_path: ("_pass_cache", self._write_dict),
            self.passall_list_path: ("_passall_cache", self._write_list),
        }
        operations = [
            (path, attr, writer, candidates[path])
            for path, (attr, writer) in writers.items()
            if candidates[path] != originals[path]
        ]
        if not operations:
            return True
        present = {path: path.exists() for path, _, _, _ in operations}
        return await self._write_many(operations, originals, present)

    async def clear_banned(self, *, allow_missing_files: bool = False) -> bool:
        """清除过期与冗余记录；显式外部删除后可将缺失名单视为空文件。"""
        async with self._lock:
            return await self._clear_banned_locked(allow_missing_files=allow_missing_files)

    async def synchronize_external_update(
        self, operation: Any, *, allow_missing_files: bool = False,
        cleanup: bool = True,
    ) -> tuple[Any, bool]:
        """Serialize external updates and refresh the in-memory ban snapshot."""
        async with self._lock:
            paths = [
                self.banlist_path, self.banall_list_path,
                self.passlist_path, self.passall_list_path,
            ]
            if not self._begin_transaction(paths):
                return None, False
            try:
                result = await operation()
                if cleanup:
                    refreshed = await self._clear_banned_locked(
                        allow_missing_files=allow_missing_files
                    )
                else:
                    await self._load_all()
                    refreshed = all(self._file_health.get(path, True) for path in paths)
                if not refreshed:
                    self._write_degraded_marker(paths, "外部更新后封禁名单刷新失败")
                    return result, False
                if not self._finish_transaction(paths):
                    return result, False
                return result, True
            except BaseException as error:
                self._write_degraded_marker(paths, f"外部封禁数据更新失败: {error}")
                try:
                    await self._load_all()
                except Exception as exc:
                    logger.error("外部封禁数据更新失败后刷新缓存也失败: {}", exc)
                raise

    async def _clear_expired(self) -> bool:
        """清除已过期(非永久)的记录，失败时不继续清理解禁名单。"""
        now = _time.time()
        ban_cache = await self._read_dict(self.banlist_path)
        pass_cache = await self._read_dict(self.passlist_path)
        banall = await self._read_list(self.banall_list_path)
        passall = await self._read_list(self.passall_list_path)
        originals = {
            self.banlist_path: copy.deepcopy(ban_cache),
            self.banall_list_path: copy.deepcopy(banall),
            self.passlist_path: copy.deepcopy(pass_cache),
            self.passall_list_path: copy.deepcopy(passall),
        }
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

        operations: list[tuple[Path, str, Any, Any]] = []
        if ban_changed:
            operations.append((self.banlist_path, "_ban_cache", self._write_dict, ban_cache))
        if len(banall_kept) != len(banall):
            operations.append((
                self.banall_list_path, "_banall_cache", self._write_list, banall_kept,
            ))
        if pass_changed:
            operations.append((self.passlist_path, "_pass_cache", self._write_dict, pass_cache))
        if len(passall_kept) != len(passall):
            operations.append((
                self.passall_list_path, "_passall_cache", self._write_list, passall_kept,
            ))
        if not operations:
            return True
        present = {path: path.exists() for path, _, _, _ in operations}
        return await self._write_many(operations, originals, present)

    async def _clear_redundant(self) -> bool:
        """清理冗余: pass 覆盖 ban(按时间), 无 ban 对应的 pass 移除。

        任一名单无法解析时跳过整个重建，避免把未知的损坏名单当作空名单，
        从而误删其它仍健康名单中的记录。
        """
        banall = await self._read_list(self.banall_list_path)
        passall = await self._read_list(self.passall_list_path)
        ban_cache = await self._read_dict(self.banlist_path)
        pass_cache = await self._read_dict(self.passlist_path)
        originals = {
            self.banlist_path: copy.deepcopy(ban_cache),
            self.banall_list_path: copy.deepcopy(banall),
            self.passlist_path: copy.deepcopy(pass_cache),
            self.passall_list_path: copy.deepcopy(passall),
        }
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

        operations = [
            (self.banlist_path, "_ban_cache", self._write_dict, ban_cache),
            (self.banall_list_path, "_banall_cache", self._write_list, banall),
            (self.passlist_path, "_pass_cache", self._write_dict, pass_cache),
            (self.passall_list_path, "_passall_cache", self._write_list, passall),
        ]
        present = {path: path.exists() for path, _, _, _ in operations}
        return await self._write_many(operations, originals, present)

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
