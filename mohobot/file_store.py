"""Async file I/O with per-file asyncio.Lock for thread-safe JSONL/JSON access.

All file operations are async (aiofiles) with per-path locks to prevent
concurrent write corruption while allowing parallel access to different files.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncio

import aiofiles
import aiofiles.os

# ── Lock Registry ─────────────────────────────────────────────

_file_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
"""Registry of per-file locks. Keyed by absolute file path.

弱引用(#137): 没有协程持有/等待、也没有 JSONLWriter 等长生命周期对象
引用时, 锁随垃圾回收自动释放, 不再按历史唯一路径无界增长; 活跃锁始终
有强引用(局部变量/实例属性/async with), 互斥与等待语义不变。
"""


def _get_lock(file_path: str) -> "asyncio.Lock":
    """Get or create an asyncio.Lock for the given file path."""
    import asyncio

    lock = _file_locks.get(file_path)
    if lock is None:
        # 先由局部变量持有强引用再登记: WeakValueDictionary 不保留值, 直接
        # 写入临时对象会在返回前被回收。
        lock = asyncio.Lock()
        _file_locks[file_path] = lock
    return lock


async def snapshot_jsonl(file_path: str | Path, destination: str | Path) -> None:
    """Copy a flushed, complete-line prefix without retiring live writers.

    Appends queued on the same path lock resume against the live file after the
    copy. A cancelled backup still drains its copy before releasing that lock.
    """
    import asyncio

    path, target = Path(file_path), Path(destination)
    lock = _get_lock(str(path.absolute()))

    def copy_complete_lines():
        target.parent.mkdir(parents=True, exist_ok=True)
        complete = 0
        offset = 0
        with path.open("rb") as source, target.open("wb") as output:
            while chunk := source.read(64 * 1024):
                output.write(chunk)
                newline = chunk.rfind(b"\n")
                if newline >= 0:
                    complete = offset + newline + 1
                offset += len(chunk)
            output.truncate(complete)

    async with lock:
        task = asyncio.create_task(asyncio.to_thread(copy_complete_lines))
        try:
            await asyncio.shield(task)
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


# ─── Path helpers ──────────────────────────────────────────────


def data_dir(base: str = "./data") -> Path:
    return Path(base)


def bot_dir(base: str, bot_id: int | str) -> Path:
    return data_dir(base) / "bots" / str(bot_id)


def history_dir(base: str, bot_id: int | str) -> Path:
    return data_dir(base) / "history" / str(bot_id)


def contexts_dir(base: str, bot_id: int | str) -> Path:
    return data_dir(base) / "contexts" / str(bot_id)


def cache_dir(base: str) -> Path:
    return data_dir(base) / "cache"


def images_dir(base: str) -> Path:
    return cache_dir(base) / "images"


# ── JSONL Writer (append-only, lock-protected) ────────────────


class JSONLWriter:
    """Append-only JSONL writer with per-file async lock.

    Usage:
        writer = JSONLWriter("./data/history/123456/private/789.jsonl")
        await writer.append({"time": ..., "message": ...})
        await writer.close()
    """

    def __init__(self, file_path: str | Path):
        self._path = Path(file_path)
        self._lock = _get_lock(str(self._path.absolute()))
        self._file = None  # Lazy-open for append
        self._retired = False

    async def _ensure_open(self):
        if self._file is None or self._file.closed:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._file = await aiofiles.open(self._path, mode="a", encoding="utf-8")

    async def append(self, data: dict[str, Any]) -> None:
        """Append one JSON line to the file (thread-safe)."""
        if self._retired:
            return
        async with self._lock:
            if self._retired:
                return
            await self._ensure_open()
            line = json.dumps(data, ensure_ascii=False) + "\n"
            await self._file.write(line)
            await self._file.flush()

    async def append_batch(self, batch: list[dict[str, Any]]) -> None:
        """Append multiple lines atomically."""
        if self._retired:
            return
        async with self._lock:
            if self._retired:
                return
            await self._ensure_open()
            lines = "\n".join(json.dumps(d, ensure_ascii=False) for d in batch) + "\n"
            await self._file.write(lines)
            await self._file.flush()

    def retire(self) -> None:
        """Permanently skip queued/new appends; close() still drains active I/O.

        This synchronous admission fence lets archive owners retire every cached
        writer before yielding. A retired writer must never reopen after thaw.
        Ordinary close() deliberately leaves non-retired writers reusable.
        """
        self._retired = True

    async def _close_locked(self) -> None:
        async with self._lock:
            if self._file is not None:
                if not self._file.closed:
                    await self._file.close()
                self._file = None

    async def close(self) -> None:
        """Drain accepted writes and close, even if the caller is cancelled."""
        import asyncio

        closing = asyncio.create_task(self._close_locked())
        cancelled = False
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        try:
            closing.result()
        finally:
            if cancelled:
                raise asyncio.CancelledError()

    @property
    def path(self) -> Path:
        return self._path


# ── JSON Reader / Writer (full-file, lock-protected) ──────────


class JsonWriteRollbackError(OSError):
    """The write failed and its post-replace compensation was not durable."""


class JsonWriteCompensatedError(OSError):
    """The write failed, but its previous contents were durably restored."""


_NO_INITIAL_VALUE = object()


async def json_read(file_path: str | Path, *, create_if_missing: Any = _NO_INITIAL_VALUE) -> Any:
    """Read under the file lock, optionally seeding only a missing archive."""
    path = Path(file_path)
    lock = _get_lock(str(path.absolute()))
    async with lock:
        if not await aiofiles.os.path.exists(path):
            if create_if_missing is _NO_INITIAL_VALUE:
                return None
            content = json.dumps(create_if_missing, ensure_ascii=False, indent=2)
            path.parent.mkdir(parents=True, exist_ok=True)
            # The small initial write cannot outlive a cancelled startup's lock.
            try:
                with path.open("x", encoding="utf-8") as f:
                    f.write(content)
            except FileExistsError:
                pass  # Another process created it; read it rather than overwrite it.
            else:
                return create_if_missing
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            content = await f.read()
        if not content.strip():
            return None
        return json.loads(content)


def _fsync_file(stream: Any) -> None:
    """Flush file contents before an atomic replacement."""
    os.fsync(stream.fileno())


def _fsync_parent_directory(directory: Path) -> None:
    """Persist a directory entry where the platform exposes directory fsync."""
    if os.name == "nt":
        return
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _replace_with_permission_retry(source: Path, destination: Path) -> None:
    """Retry short Windows sharing violations a bounded number of times."""
    delays = (0.01, 0.025, 0.05, 0.1)
    for attempt in range(len(delays) + 1):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 5 or attempt == len(delays):
                raise
            time.sleep(delays[attempt])


async def _replace_with_permission_retry_async(source: Path, destination: Path) -> None:
    """Run bounded replace retries off-loop and drain the worker on cancellation."""
    import asyncio

    worker = asyncio.create_task(asyncio.to_thread(_replace_with_permission_retry, source, destination))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                if current is not None:
                    current.uncancel()
            except Exception:
                break
        if worker.done() and not worker.cancelled():
            worker.exception()  # retrieve a simultaneous replace failure
        raise


def _json_file_signature(path: Path) -> tuple[Any, ...] | None:
    """Return metadata plus a content digest; only ENOENT means missing."""
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            digest = hashlib.sha256(stream.read()).hexdigest()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, digest)


async def _json_write_if_unchanged_locked(
    path: Path,
    data: Any,
    expected_signature: tuple[Any, ...] | None,
    pretty: bool = True,
) -> tuple[Any, ...] | None:
    """Replace JSON only when the caller's version token still matches.

    The temporary file is fsynced before replacement.  A directory fsync is
    attempted after replacement on POSIX; if that durability step fails, the
    previous bytes are restored before the error is propagated.
    """
    import asyncio

    kwargs = {"ensure_ascii": False}
    if pretty:
        kwargs["indent"] = 2
    content = json.dumps(data, **kwargs)
    old_bytes = None
    old_mode = 0o600
    try:
        with path.open("rb") as original:
            old_bytes = original.read()
            info = os.fstat(original.fileno())
        old_mode = stat.S_IMODE(info.st_mode)
        old_signature = (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, hashlib.sha256(old_bytes).hexdigest(),
        )
    except FileNotFoundError:
        old_signature = None
    if old_signature != expected_signature:
        return None
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=path.parent,
    )
    temporary_path = Path(temporary)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, old_mode)
        os.close(fd)
        fd = -1
        if not hasattr(os, "fchmod"):
            os.chmod(temporary_path, old_mode)

        def write_and_sync() -> None:
            with temporary_path.open("w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                _fsync_file(stream)

        writer_task = asyncio.create_task(asyncio.to_thread(write_and_sync))
        try:
            await asyncio.shield(writer_task)
        except asyncio.CancelledError:
            # A thread cannot be cancelled. Drain it before temp-file cleanup or
            # caller compensation can race with an unfinished write.
            current = asyncio.current_task()
            while not writer_task.done():
                try:
                    await asyncio.shield(writer_task)
                except asyncio.CancelledError:
                    if current is not None:
                        current.uncancel()
                except Exception:
                    break
            raise
        if path.is_symlink():
            raise OSError(f"conditional JSON write refuses symlink: {path}")
        if _json_file_signature(path) != expected_signature:
            return None
        await _replace_with_permission_retry_async(temporary_path, path)
        if os.name != "nt":
            try:
                _fsync_parent_directory(path.parent)
            except OSError as durability_error:
                # os.replace already committed the new inode. Restore the old
                # bytes so callers still get an all-or-nothing failure.
                try:
                    if old_bytes is None:
                        path.unlink(missing_ok=True)
                    else:
                        rollback_fd, rollback_name = tempfile.mkstemp(
                            prefix=f".{path.name}-rollback-", suffix=".tmp", dir=path.parent,
                        )
                        rollback = Path(rollback_name)
                        try:
                            if hasattr(os, "fchmod"):
                                os.fchmod(rollback_fd, old_mode)
                            with os.fdopen(rollback_fd, "wb") as stream:
                                rollback_fd = -1
                                stream.write(old_bytes)
                                stream.flush()
                                os.fsync(stream.fileno())
                            if rollback_fd >= 0:
                                os.close(rollback_fd)
                            await _replace_with_permission_retry_async(rollback, path)
                        finally:
                            if rollback_fd >= 0:
                                os.close(rollback_fd)
                            rollback.unlink(missing_ok=True)
                    try:
                        _fsync_parent_directory(path.parent)
                    except OSError as rollback_sync_error:
                        raise JsonWriteRollbackError(
                            f"conditional JSON write rollback directory sync failed for {path}: "
                            f"{rollback_sync_error}"
                        ) from rollback_sync_error
                except JsonWriteRollbackError:
                    raise
                except OSError as rollback_error:
                    raise JsonWriteRollbackError(
                        f"conditional JSON write rollback failed for {path}: {rollback_error}"
                    ) from rollback_error
                raise JsonWriteCompensatedError(
                    f"conditional JSON write failed; previous contents restored for {path}: "
                    f"{durability_error}"
                ) from durability_error
        return _json_file_signature(path)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # The caller still receives the original write error; cleanup is best effort.
            pass


async def json_write(file_path: str | Path, data: Any, pretty: bool = True) -> None:
    """Write data as JSON to a file with lock protection."""
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = _get_lock(str(path.absolute()))
    async with lock:
        kwargs = {"ensure_ascii": False}
        if pretty:
            kwargs["indent"] = 2
        content = json.dumps(data, **kwargs)
        async with aiofiles.open(path, "w", encoding="utf-8") as f:
            await f.write(content)


async def json_write_if_unchanged(
    file_path: str | Path,
    data: Any,
    expected_signature: tuple[Any, ...] | None,
    pretty: bool = True,
) -> tuple[Any, ...] | None:
    """Conditionally replace a regular JSON file under its shared path lock.

    This narrow compare-and-replace API is for stores that carry a validated
    file signature. It refuses symlinks so replacing a link cannot silently
    change its meaning. Returns the new signature, or None when the file version
    changed before replacement. As with the lock registry, coordination is
    process-local; callers that need cross-process transactions need a stronger
    storage primitive.
    """
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = _get_lock(str(path.absolute()))
    async with lock:
        try:
            if path.is_symlink():
                raise OSError(f"conditional JSON write refuses symlink: {path}")
        except OSError:
            raise
        return await _json_write_if_unchanged_locked(
            path, data, expected_signature, pretty
        )


async def json_update(
    file_path: str | Path,
    update_fn: Any,
    default: Any = None,
    pretty: bool = True,
) -> Any:
    """原子"读-改-写": 持锁期间完成整个 read → update_fn → write。

    与分别调用 json_read + json_write 不同,锁覆盖整个流程,
    避免并发 append/修改时丢失更新(读改写竞态)。
    """
    path = Path(file_path)
    lock = _get_lock(str(path.absolute()))
    async with lock:
        if await aiofiles.os.path.exists(path):
            async with aiofiles.open(path, "r", encoding="utf-8") as f:
                content = await f.read()
            if content.strip():
                try:
                    data = json.loads(content)
                except json.JSONDecodeError:
                    data = default
            else:
                data = default
        else:
            data = default

        new_data = update_fn(data)

        path.parent.mkdir(parents=True, exist_ok=True)
        kwargs = {"ensure_ascii": False}
        if pretty:
            kwargs["indent"] = 2
        async with aiofiles.open(path, "w", encoding="utf-8") as f:
            await f.write(json.dumps(new_data, **kwargs))
        return new_data


# ── JSONL Reader (read-only, lock-protected) ──────────────────

_TAIL_READ_CHUNK = 64 * 1024  # jsonl_read_tail 反向分块读取的块大小(字节)


async def jsonl_read_all(file_path: str | Path) -> list[dict[str, Any]]:
    """Read all lines from a JSONL file with lock protection."""
    path = Path(file_path)
    lock = _get_lock(str(path.absolute()))
    async with lock:
        if not await aiofiles.os.path.exists(path):
            return []
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            content = await f.read()
    lines = [line.strip() for line in content.split("\n") if line.strip()]
    result: list[dict[str, Any]] = []
    for line in lines:
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return result


async def jsonl_read_tail(file_path: str | Path, n: int = 10) -> list[dict[str, Any]]:
    """Read the last N lines from a JSONL file without loading the whole file.

    Reads backwards in fixed-size chunks until N complete nonblank logical
    lines are found. Only the unfinished line spans chunks, so a long blank
    suffix is processed once rather than repeatedly copied/scanned. UTF-8
    fragments are joined before decoding, including very long final lines.
    Semantics are kept identical to the previous full-read version: same
    per-path lock, blank lines skipped, malformed JSON lines skipped, the last
    line is returned even without a trailing newline, and universal newlines
    (``\r\n``, lone ``\r``, ``\n``) all delimit lines.
    """
    path = Path(file_path)
    if n <= 0:
        return []
    lock = _get_lock(str(path.absolute()))
    async with lock:
        if not await aiofiles.os.path.exists(path):
            return []

        async with aiofiles.open(path, "rb") as f:
            await f.seek(0, 2)
            pos = await f.tell()
            lines: list[str] = []  # newest first, including malformed nonblank lines
            fragments: list[bytes] = []  # unfinished line, rightmost fragment first

            def finish_line(part: bytes) -> None:
                fragments.append(part)
                line = b"".join(reversed(fragments)).decode("utf-8", "replace").strip()
                fragments.clear()
                if line:
                    lines.append(line)

            while pos > 0 and len(lines) < n:
                step = min(_TAIL_READ_CHUNK, pos)
                pos -= step
                await f.seek(pos)
                # CRLF yields one extra empty piece, which blank filtering ignores.
                pieces = (await f.read(step)).replace(b"\r", b"\n").split(b"\n")
                for part in reversed(pieces[1:]):
                    finish_line(part)
                    if len(lines) == n:
                        break
                if len(lines) < n:
                    fragments.append(pieces[0])
            if pos == 0 and len(lines) < n:
                finish_line(b"")

    result: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return result


# ── File Listing & Utilities ──────────────────────────────────


async def list_json_files(directory: str | Path) -> list[Path]:
    """List all .json files in a directory (non-recursive)."""
    path = Path(directory)
    if not await aiofiles.os.path.exists(path):
        return []
    entries = await aiofiles.os.listdir(path)
    return [path / e for e in entries if e.endswith(".json")]


async def list_jsonl_files(directory: str | Path) -> list[Path]:
    """List all .jsonl files in a directory (non-recursive)."""
    path = Path(directory)
    if not await aiofiles.os.path.exists(path):
        return []
    entries = await aiofiles.os.listdir(path)
    return [path / e for e in entries if e.endswith(".jsonl")]


async def file_size(file_path: str | Path) -> int:
    """Get file size in bytes."""
    path = Path(file_path)
    if not await aiofiles.os.path.exists(path):
        return 0
    stat = await aiofiles.os.stat(path)
    return stat.st_size


async def ensure_dir(path: str | Path) -> Path:
    """Ensure a directory exists, creating it if necessary."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p
