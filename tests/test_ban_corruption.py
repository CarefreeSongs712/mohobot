"""Issue #228: 封禁名单损坏与原子写入回归。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


def _tmp() -> Path:
    return Path(tempfile.mkdtemp(prefix="ban-corrupt-"))


async def test_corrupt_ban_list_without_snapshot_fails_closed_and_preserves_file() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    ban_dir = root / "ban"
    ban_dir.mkdir(parents=True)
    damaged = b'{"group:1": ['
    (ban_dir / "ban_list.json").write_bytes(damaged)
    (ban_dir / "banall_list.json").write_text("[]", encoding="utf-8")
    (ban_dir / "pass_list.json").write_text("{}", encoding="utf-8")
    (ban_dir / "passall_list.json").write_text("[]", encoding="utf-8")

    store = BanStore(root, cache_ttl=0)
    banned, reason = await store.is_banned("group:1", "123")
    assert banned is True
    assert reason and "安全降级" in reason
    assert (ban_dir / "ban_list.json").read_bytes() == damaged

    assert await store.upsert("ban", "456", session_key="group:1") is False
    assert (ban_dir / "ban_list.json").read_bytes() == damaged


async def test_empty_or_invalid_record_ban_list_fails_closed() -> None:
    from mohobot.ban.store import BanStore

    for content in ("", '{"group:1": [{"uid": "123", "time": "bad"}]}'):
        root = _tmp()
        ban_dir = root / "ban"
        ban_dir.mkdir(parents=True)
        (ban_dir / "ban_list.json").write_text(content, encoding="utf-8")
        (ban_dir / "banall_list.json").write_text("[]", encoding="utf-8")
        (ban_dir / "pass_list.json").write_text("{}", encoding="utf-8")
        (ban_dir / "passall_list.json").write_text("[]", encoding="utf-8")

        store = BanStore(root, cache_ttl=0)
        banned, reason = await store.is_banned("group:1", "123")
        assert banned is True
        assert reason and "安全降级" in reason
        assert (ban_dir / "ban_list.json").read_text(encoding="utf-8") == content


async def test_corrupt_pass_list_ignores_exemption_but_healthy_ban_still_works() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    ban_dir = root / "ban"
    ban_dir.mkdir(parents=True)
    (ban_dir / "ban_list.json").write_text(
        json.dumps({"group:1": [{"uid": "123", "time": 0, "reason": "blocked"}]}),
        encoding="utf-8",
    )
    (ban_dir / "banall_list.json").write_text("[]", encoding="utf-8")
    damaged = b"[not-a-dict]"
    (ban_dir / "pass_list.json").write_bytes(damaged)
    (ban_dir / "passall_list.json").write_text("[]", encoding="utf-8")

    store = BanStore(root, cache_ttl=0)
    assert (await store.is_banned("group:1", "123")) == (True, "blocked")
    assert (await store.is_banned("group:1", "999"))[0] is False
    assert await store.upsert("pass", "123", session_key="group:1") is False
    assert (ban_dir / "pass_list.json").read_bytes() == damaged


async def test_reload_corruption_retains_last_trusted_snapshot() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root)  # Exercise the default 60-second cache window.
    assert await store.upsert("ban", "123", session_key="group:1", reason="trusted")
    assert (await store.is_banned("group:1", "123")) == (True, "trusted")

    store.banlist_path.write_text("{broken", encoding="utf-8")
    banned, reason = await store.is_banned("group:1", "123")
    assert banned is True
    assert reason == "trusted"
    assert await store.upsert("ban", "456", session_key="group:1") is False
    assert store.banlist_path.read_text(encoding="utf-8") == "{broken"


async def test_write_failure_keeps_disk_and_cache_unchanged() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root)
    assert await store.upsert("ban", "123", session_key="group:1", reason="before")
    before = store.banlist_path.read_bytes()

    with patch(
        "mohobot.ban.store.json_write_if_unchanged",
        new=AsyncMock(side_effect=OSError("disk full")),
    ):
        assert await store.upsert("ban", "456", session_key="group:1") is False

    assert store.banlist_path.read_bytes() == before
    data = await store.get_all()
    assert [item["uid"] for item in data["ban"]["group:1"]] == ["123"]


async def test_conditional_json_write_replace_failure_preserves_original() -> None:
    from mohobot.file_store import _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    path.write_text('{"old": true}', encoding="utf-8")
    signature = _json_file_signature(path)

    with patch("mohobot.file_store.os.replace", side_effect=OSError("replace failed")):
        try:
            await json_write_if_unchanged(path, {"new": True}, signature)
        except OSError as exc:
            assert "replace failed" in str(exc)
        else:
            raise AssertionError("replace failure must propagate")

    assert path.read_text(encoding="utf-8") == '{"old": true}'
    assert not list(root.glob(".state.json-*.tmp"))


async def test_conditional_json_replace_retries_transient_windows_sharing_violation() -> None:
    import os

    from mohobot.file_store import _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    path.write_text('{"old": true}', encoding="utf-8")
    signature = _json_file_signature(path)
    real_replace = os.replace
    attempts = 0

    def fail_once(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            error = PermissionError("sharing violation")
            error.winerror = 5
            raise error
        return real_replace(src, dst)

    with patch("mohobot.file_store.os.replace", side_effect=fail_once):
        assert await json_write_if_unchanged(path, {"new": True}, signature)
    assert attempts == 2
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
    assert not list(root.glob(".state.json-*.tmp"))


async def test_conditional_json_replace_persistent_permission_error_is_bounded_and_cleans_temp() -> None:
    from mohobot.file_store import _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    original = '{"old": true}'
    path.write_text(original, encoding="utf-8")
    signature = _json_file_signature(path)
    attempts = 0

    def fail_always(src, dst):
        nonlocal attempts
        attempts += 1
        error = PermissionError("sharing violation")
        error.winerror = 5
        raise error

    with patch("mohobot.file_store.os.replace", side_effect=fail_always):
        with pytest.raises(PermissionError, match="sharing violation"):
            await json_write_if_unchanged(path, {"new": True}, signature)
    assert attempts == 5
    assert path.read_text(encoding="utf-8") == original
    assert not list(root.glob(".state.json-*.tmp"))


async def test_directory_fsync_failure_restores_original_and_propagates() -> None:
    import os

    from mohobot.file_store import JsonWriteRollbackError, _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    original = b'{"old": true}'
    path.write_bytes(original)
    signature = _json_file_signature(path)
    if os.name == "nt":
        events = []
        real_replace = os.replace
        from mohobot.file_store import _fsync_file
        real_sync = _fsync_file

        def track_fsync(stream):
            events.append("fsync")
            return real_sync(stream)

        def track_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        with patch("mohobot.file_store._fsync_file", side_effect=track_fsync), patch(
            "mohobot.file_store.os.replace", side_effect=track_replace,
        ):
            assert await json_write_if_unchanged(path, {"new": True}, signature)
        assert events.count("fsync") >= 1
        assert events.index("fsync") < events.index("replace")
        assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
        return

    calls = 0
    directory_syncs = 0
    real_fsync = os.fsync
    from mohobot.file_store import _fsync_parent_directory
    real_parent_sync = _fsync_parent_directory

    def fail_directory_fsync(fd):
        nonlocal calls
        calls += 1
        return real_fsync(fd)

    def fail_parent_sync(directory):
        nonlocal directory_syncs
        directory_syncs += 1
        if directory_syncs == 1:
            raise OSError("directory sync failed")
        return real_parent_sync(directory)

    with patch("mohobot.file_store.os.fsync", side_effect=fail_directory_fsync), patch(
        "mohobot.file_store._fsync_parent_directory", side_effect=fail_parent_sync,
    ):
        try:
            await json_write_if_unchanged(path, {"new": True}, signature)
        except OSError as exc:
            assert "directory sync failed" in str(exc)
        else:
            raise AssertionError("directory fsync failure must propagate")
    assert path.read_bytes() == original

    rollback_calls = 0

    def fail_directory_and_rollback_fsync(fd):
        nonlocal rollback_calls
        rollback_calls += 1
        if rollback_calls in (2, 4):
            raise OSError("sync unavailable")
        return real_fsync(fd)

    with patch(
        "mohobot.file_store.os.fsync", side_effect=fail_directory_and_rollback_fsync
    ):
        try:
            await json_write_if_unchanged(path, {"new": True}, _json_file_signature(path))
        except JsonWriteRollbackError as exc:
            assert "rollback directory sync failed" in str(exc)
        else:
            raise AssertionError("failed rollback directory sync must be explicit")


async def test_conditional_json_write_rejects_stale_signature_and_symlink() -> None:
    from mohobot.file_store import _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    path.write_text('{"old": true}', encoding="utf-8")
    signature = _json_file_signature(path)
    path.write_text('{"external": true}', encoding="utf-8")

    assert await json_write_if_unchanged(path, {"new": True}, signature) is None
    assert path.read_text(encoding="utf-8") == '{"external": true}'

    target = root / "target.json"
    target.write_text('{"target": true}', encoding="utf-8")
    link = root / "link.json"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError):
        return  # Symlinks may be unavailable on some test platforms.
    try:
        await json_write_if_unchanged(link, {"new": True}, _json_file_signature(link))
    except OSError as exc:
        assert "refuses symlink" in str(exc)
    else:
        raise AssertionError("symlink replacement must be refused")
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == '{"target": true}'


async def test_single_file_cancellation_finishes_marker_and_preserves_file() -> None:
    import threading

    from mohobot.ban.store import BanStore
    from mohobot.file_store import _fsync_file, _json_file_signature

    for operation in ("upsert", "delete"):
        store = BanStore(_tmp(), cache_ttl=0)
        assert await store.upsert("ban", "123", session_key="group:1", reason="trusted")
        before = store.banlist_path.read_bytes()
        ready = threading.Event()
        release = threading.Event()
        real_fsync_file = _fsync_file
        file_syncs = 0

        candidate_name = f".{store.banlist_path.name}-"

        def gated_fsync_file(stream):
            nonlocal file_syncs
            if not Path(stream.name).name.startswith(candidate_name):
                return real_fsync_file(stream)
            file_syncs += 1
            if file_syncs == 1:
                ready.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test fsync gate timed out")
            return real_fsync_file(stream)

        with patch("mohobot.file_store._fsync_file", side_effect=gated_fsync_file):
            task = asyncio.create_task(
                store.upsert("ban", "456", session_key="group:1")
                if operation == "upsert"
                else store.delete("ban", "123", session_key="group:1")
            )
            await asyncio.to_thread(ready.wait, 5)
            assert ready.is_set(), "conditional file writer must enter fsync"
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done(), "writer thread must drain before cancellation returns"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert store.banlist_path.read_bytes() == before
        assert store._marker_state() == "healthy"
        assert not store._active_marker.exists()
        assert _json_file_signature(store.banlist_path) == store._file_signatures[store.banlist_path]
        assert await store.upsert("ban", "789", session_key="group:1", reason="after cancel")
        restarted = BanStore(store._dir.parent, cache_ttl=0)
        assert await restarted.upsert("ban", "987", session_key="group:1")


async def test_missing_trusted_ban_file_keeps_snapshot_and_refuses_write() -> None:
    from mohobot.ban.store import BanStore

    store = BanStore(_tmp())
    assert await store.upsert("ban", "123", session_key="group:1", reason="trusted")
    store.banlist_path.unlink()

    assert await store.is_banned("group:1", "123") == (True, "trusted")
    assert await store.upsert("ban", "456", session_key="group:1") is False
    assert not store.banlist_path.exists()


async def test_reset_rejects_corrupt_list_without_mutating_other_lists() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1")
    assert await store.upsert("pass", "123", session_key="group:1")
    store.banlist_path.write_text("{broken", encoding="utf-8")
    pass_before = store.passlist_path.read_bytes()

    assert await store.reset_user("123") is False
    assert store.banlist_path.read_text(encoding="utf-8") == "{broken"
    assert store.passlist_path.read_bytes() == pass_before


async def test_reset_rolls_back_prior_file_when_later_write_fails() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1")
    assert await store.upsert("pass", "123", session_key="group:1")
    pass_before = store.passlist_path.read_bytes()
    passall_before = store.passall_list_path.exists()

    async def fail_passall(path, _data):
        if path == store.passall_list_path:
            return False
        return await original_write_list(path, _data)

    original_write_list = store._write_list
    with patch.object(store, "_write_list", side_effect=fail_passall):
        assert await store.reset_user("123") is False

    assert store.passlist_path.read_bytes() == pass_before
    assert store.passall_list_path.exists() is passall_before
    assert (await store.is_banned("group:1", "123")) == (False, "无理由")


async def test_cleanup_compensates_when_later_file_write_fails() -> None:
    from mohobot.ban.store import BanStore

    store = BanStore(_tmp(), cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1", reason="blocked")
    assert await store.upsert("pass", "123", session_key="group:1", reason="exempt")
    paths = (
        store.banlist_path, store.banall_list_path,
        store.passlist_path, store.passall_list_path,
    )
    before = {path: path.read_bytes() if path.exists() else None for path in paths}
    write_dict = store._write_dict

    async def fail_pass_write(path, data):
        if path == store.passlist_path:
            return False
        return await write_dict(path, data)

    with patch.object(store, "_write_dict", side_effect=fail_pass_write):
        assert await store.clear_banned() is False

    assert {path: path.read_bytes() if path.exists() else None for path in paths} == before
    assert await store.is_banned("group:1", "123") == (False, "exempt")
    assert store._marker_state() == "healthy"


async def test_expired_cleanup_compensates_when_second_changed_file_fails() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    store.banlist_path.write_text(
        json.dumps({"group:1": [{"uid": "123", "time": 1, "reason": "expired"}]}),
        encoding="utf-8",
    )
    store.passlist_path.write_text(
        json.dumps({"group:1": [{"uid": "456", "time": 1, "reason": "expired"}]}),
        encoding="utf-8",
    )
    paths = (store.banlist_path, store.banall_list_path, store.passlist_path, store.passall_list_path)
    before = {path: path.read_bytes() if path.exists() else None for path in paths}
    write_dict = store._write_dict

    async def fail_pass_write(path, data):
        if path == store.passlist_path:
            return False
        return await write_dict(path, data)

    with patch.object(store, "_write_dict", side_effect=fail_pass_write):
        assert await store.clear_banned() is False

    after = {path: path.read_bytes() if path.exists() else None for path in paths}
    assert {path: json.loads(value) if value is not None else None for path, value in after.items()} == {
        path: json.loads(value) if value is not None else None for path, value in before.items()
    }
    assert store._marker_state() == "healthy"


async def test_expired_cleanup_cancellation_compensates_changed_file() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    store.banlist_path.write_text(
        json.dumps({"group:1": [{"uid": "123", "time": 1, "reason": "expired"}]}),
        encoding="utf-8",
    )
    store.passlist_path.write_text(
        json.dumps({"group:1": [{"uid": "456", "time": 1, "reason": "expired"}]}),
        encoding="utf-8",
    )
    paths = (store.banlist_path, store.banall_list_path, store.passlist_path, store.passall_list_path)
    before = {
        path: json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        for path in paths
    }
    write_dict = store._write_dict
    cancelled = False

    async def cancel_pass_write(path, data):
        nonlocal cancelled
        if path == store.passlist_path and not cancelled:
            cancelled = True
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return await write_dict(path, data)

    with patch.object(store, "_write_dict", side_effect=cancel_pass_write):
        try:
            await store.clear_banned()
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cleanup cancellation should propagate")

    after = {
        path: json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        for path in paths
    }
    assert after == before
    assert store._marker_state() == "healthy"


async def test_redundant_cleanup_compensates_when_later_file_write_fails() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    store.banlist_path.write_text(
        json.dumps({"group:1": [{"uid": "123", "time": 0, "reason": "blocked"}]}),
        encoding="utf-8",
    )
    store.passlist_path.write_text(
        json.dumps({"group:1": [{"uid": "123", "time": 0, "reason": "exempt"}]}),
        encoding="utf-8",
    )
    await store._load_all()
    before = {
        store.banlist_path: json.loads(store.banlist_path.read_text(encoding="utf-8")),
        store.banall_list_path: None,
        store.passlist_path: json.loads(store.passlist_path.read_text(encoding="utf-8")),
        store.passall_list_path: None,
    }
    write_list = store._write_list

    async def fail_banall(path, data):
        if path == store.banall_list_path:
            return False
        return await write_list(path, data)

    with patch.object(store, "_write_list", side_effect=fail_banall):
        assert await store._clear_redundant() is False

    for path, expected in before.items():
        actual = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        assert actual == expected
    assert store._marker_state() == "healthy"


async def test_ban_store_instances_share_directory_lock() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    first = BanStore(root, cache_ttl=0)
    second = BanStore(root, cache_ttl=0)
    assert first._lock is second._lock

    async with first._lock:
        write = asyncio.create_task(
            second.upsert("ban", "456", session_key="group:1", reason="serialized")
        )
        await asyncio.sleep(0.01)
        assert not write.done(), "same-directory BanStore writes must serialize"
    assert await asyncio.wait_for(write, timeout=5)
    assert await first.is_banned("group:1", "456") == (True, "serialized")


async def test_failed_reset_compensation_is_sticky_and_fail_closed() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1", reason="blocked")
    assert await store.upsert("pass", "123", session_key="group:1", reason="exempt")
    write_dict = store._write_dict
    write_list = store._write_list
    pass_writes = 0

    async def fail_passall(path, data):
        if path == store.passall_list_path:
            return False
        return await write_list(path, data)

    async def fail_pass_rollback(path, data):
        nonlocal pass_writes
        if path == store.passlist_path:
            pass_writes += 1
            if pass_writes == 2:
                return False
        return await write_dict(path, data)

    with patch.object(store, "_write_list", side_effect=fail_passall), patch.object(
        store, "_write_dict", side_effect=fail_pass_rollback
    ):
        assert await store.reset_user("123") is False

    assert store._degraded_marker.is_file()
    assert (await store.is_banned("group:1", "123"))[0] is True
    assert all(item["degraded"] for item in (await store.get_all())["file_status"].values())
    restarted = BanStore(root, cache_ttl=0)
    assert (await restarted.is_banned("group:1", "123"))[0] is True
    assert await restarted.upsert("ban", "123", session_key="group:1") is False


async def test_reset_cancellation_compensates_all_files() -> None:
    from mohobot.ban.store import BanStore

    store = BanStore(_tmp(), cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1", reason="blocked")
    assert await store.upsert("pass", "123", session_key="group:1", reason="exempt")
    paths = (
        store.banlist_path, store.banall_list_path,
        store.passlist_path, store.passall_list_path,
    )
    before = {path: path.read_bytes() if path.exists() else None for path in paths}
    write_list = store._write_list
    cancelled = False

    async def cancel_at_passall(path, data):
        nonlocal cancelled
        if path == store.passall_list_path and not cancelled:
            cancelled = True
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return await write_list(path, data)

    with patch.object(store, "_write_list", side_effect=cancel_at_passall):
        try:
            await store.reset_user("123")
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("reset cancellation should propagate")

    assert {path: path.read_bytes() if path.exists() else None for path in paths} == before
    assert store._marker_state() == "healthy"
    assert await store.is_banned("group:1", "123") == (False, "exempt")


async def test_uncertain_single_file_rollback_marks_store_degraded() -> None:
    import os

    from mohobot.ban import store as ban_store_module
    from mohobot.ban.store import BanStore
    from mohobot.file_store import JsonWriteRollbackError

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1", reason="trusted")
    real_writer = ban_store_module.json_write_if_unchanged
    writer_errors = []

    async def uncertain_writer(*args, **kwargs):
        # Windows has no directory-fsync compensation branch; exercise the
        # BanStore error boundary there rather than simulating POSIX syscalls.
        if os.name == "nt":
            writer_errors.append("injected Windows writer failure")
            raise JsonWriteRollbackError(writer_errors[-1])
        with patch(
            "mohobot.file_store._fsync_parent_directory",
            side_effect=OSError("simulated directory durability failure"),
        ) as sync:
            try:
                return await real_writer(*args, **kwargs)
            except JsonWriteRollbackError as exc:
                assert sync.call_count == 2
                writer_errors.append(str(exc))
                raise

    with patch.object(ban_store_module, "json_write_if_unchanged", side_effect=uncertain_writer):
        assert await store.upsert("ban", "456", session_key="group:1") is False

    assert len(writer_errors) == 1
    assert store._marker_state() == "active"
    assert store._active_marker.is_file()
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "999") == (True, "封禁名单损坏，已安全降级拦截")
    assert await restarted.upsert("ban", "789", session_key="group:1") is False


async def test_reset_rollback_preserves_changed_new_file() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1")
    assert not store.passall_list_path.exists()
    external = b'[{"uid":"external","time":0,"reason":"keep"}]'
    real_write = store._write_list

    async def fail_later(path, data):
        if path == store.banall_list_path:
            assert store.passall_list_path.is_file()
            store.passall_list_path.write_bytes(external)
            return False
        return await real_write(path, data)

    with patch.object(store, "_write_list", side_effect=fail_later):
        assert await store.reset_user("123") is False

    assert store.passall_list_path.read_bytes() == external
    assert store._marker_state() == "active"
    assert (await BanStore(root, cache_ttl=0).is_banned("group:1", "unknown"))[0] is True


async def test_reset_rollback_preserves_same_length_rewrite() -> None:
    import os

    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1")
    path = store.passall_list_path
    assert not path.exists()
    write_list = store._write_list
    external = b""

    async def fail_later(destination, data):
        nonlocal external
        if destination != store.banall_list_path:
            return await write_list(destination, data)
        original_stat = path.stat()
        original = path.read_bytes()
        external = original.replace(b"[", b"{", 1).replace(b"]", b"}", 1)
        assert len(external) == len(original) and external != original
        path.write_bytes(external)
        os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert path.stat().st_mtime_ns == original_stat.st_mtime_ns
        return False

    with patch.object(store, "_write_list", side_effect=fail_later):
        assert await store.reset_user("123") is False

    assert external and path.read_bytes() == external
    assert store._marker_state() == "active"
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "999") == (True, "封禁名单损坏，已安全降级拦截")


async def test_reset_rollback_preserves_symlink_replacement() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    target = root / "external.json"
    target.write_bytes(b"[]")
    link = store.passall_list_path.with_name("replacement.json")
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("symlinks are unavailable on this platform")
    assert await store.upsert("ban", "123", session_key="group:1")
    path = store.passall_list_path
    assert not path.exists()
    write_list = store._write_list

    async def fail_later(destination, data):
        if destination != store.banall_list_path:
            return await write_list(destination, data)
        assert path.is_file() and not path.is_symlink()
        link.replace(path)
        return False

    with patch.object(store, "_write_list", side_effect=fail_later):
        assert await store.reset_user("123") is False

    assert path.is_symlink() and path.resolve() == target.resolve()
    assert target.read_bytes() == b"[]"
    assert store._marker_state() == "active"
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "999") == (True, "封禁名单损坏，已安全降级拦截")


async def test_redundant_cleanup_rollback_removes_new_file() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1")
    path = store.banall_list_path
    assert not path.exists()
    write_list = store._write_list
    saw_created_file = False

    async def fail_later(destination, data):
        nonlocal saw_created_file
        if destination != store.passall_list_path:
            return await write_list(destination, data)
        saw_created_file = path.is_file()
        return False

    with patch.object(store, "_write_list", side_effect=fail_later):
        assert await store._clear_redundant() is False

    assert saw_created_file and not path.exists()
    assert store._marker_state() == "healthy"
    restarted = BanStore(root, cache_ttl=0)
    assert (await restarted.is_banned("group:1", "123"))[0] is True
    assert await restarted.is_banned("group:1", "999") == (False, None)


async def test_transaction_marker_failure_blocks_mutation_and_survives_restart() -> None:
    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    before = {path: path.read_bytes() if path.exists() else None for path in (
        store.banlist_path, store.banall_list_path, store.passlist_path, store.passall_list_path,
    )}
    with patch.object(store, "_write_marker_state", return_value=False):
        assert await store.upsert("ban", "123", session_key="group:1") is False
    assert {path: path.read_bytes() if path.exists() else None for path in before} == before
    assert (await store.is_banned("group:1", "123"))[0] is True

    # A leftover intent marker is ambiguous after a crash, so restart must fail closed.
    restarted = BanStore(root, cache_ttl=0)
    restarted._transaction_marker_temp.write_text("incomplete marker", encoding="utf-8")
    restarted = BanStore(root, cache_ttl=0)
    assert (await restarted.is_banned("group:1", "unknown"))[0] is True
    assert await restarted.upsert("ban", "456", session_key="group:1") is False
    restarted._transaction_marker_temp.unlink()


async def test_marker_replace_retries_transient_permission_error_and_cleans_temp() -> None:
    import os

    from mohobot.ban.store import BanStore

    store = BanStore(_tmp(), cache_ttl=0)
    real_replace = os.replace
    failed_once = False

    def replace_once(src, dst):
        nonlocal failed_once
        if Path(dst) == store._degraded_marker and not failed_once:
            failed_once = True
            error = PermissionError("sharing violation")
            error.winerror = 5
            raise error
        return real_replace(src, dst)

    with patch("mohobot.file_store.os.replace", side_effect=replace_once):
        assert await store.upsert("ban", "123", session_key="group:1") is True
    assert failed_once
    assert store._marker_state() == "healthy"
    assert not list(store._degraded_marker.parent.glob(".ban-transaction-state-*.tmp"))


async def test_marker_replace_persistent_permission_error_fails_closed_without_temp() -> None:
    import os

    from mohobot.ban.store import BanStore

    root = _tmp()
    store = BanStore(root, cache_ttl=0)
    real_replace = os.replace

    def fail_marker_replace(src, dst):
        if Path(dst) == store._degraded_marker:
            error = PermissionError("sharing violation")
            error.winerror = 5
            raise error
        return real_replace(src, dst)

    with patch("mohobot.file_store.os.replace", side_effect=fail_marker_replace):
        assert await store.upsert("ban", "123", session_key="group:1") is False
    assert not list(store._degraded_marker.parent.glob(".ban-transaction-state-*.tmp"))
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.upsert("ban", "456", session_key="group:1") is False


async def test_restore_clears_orphan_marker_temps_and_finish_verifies_health() -> None:
    from mohobot.ban.store import BanStore

    store = BanStore(_tmp(), cache_ttl=0)
    orphan_active = store._active_marker.parent / ".ban-transaction-active-orphan.tmp"
    orphan_state = store._active_marker.parent / ".ban-transaction-state-orphan.tmp"
    orphan_legacy = store._transaction_marker_temp
    for path in (orphan_active, orphan_state, orphan_legacy):
        path.write_text("orphan", encoding="utf-8")
    paths = [store.banlist_path, store.banall_list_path, store.passlist_path, store.passall_list_path]
    async with store._lock:
        assert store._begin_restore_transaction(paths)
        for path in (orphan_active, orphan_state, orphan_legacy):
            assert not path.exists()
        assert store._finish_transaction(paths)
    assert store._marker_state() == "healthy"
    assert not store._marker_blocks_access()


async def test_successful_single_write_clears_intent_marker() -> None:
    from mohobot.ban.store import BanStore

    store = BanStore(_tmp(), cache_ttl=0)
    assert await store.upsert("ban", "123", session_key="group:1") is True
    assert store._marker_state() == "healthy"
    assert not store._transaction_marker_temp.exists()
    assert await store.is_banned("group:1", "123") == (True, "无理由")


async def test_content_digest_detects_same_length_rewrite_and_fsync_precedes_replace() -> None:
    import os

    from mohobot.file_store import _json_file_signature, json_write_if_unchanged

    root = _tmp()
    path = root / "state.json"
    path.write_bytes(b'{"a":1}')
    old_stat = path.stat()
    original_signature = _json_file_signature(path)
    path.write_bytes(b'{"b":2}')
    os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert _json_file_signature(path) != original_signature
    assert await json_write_if_unchanged(path, {"new": True}, original_signature) is None
    assert path.read_bytes() == b'{"b":2}'

    signature = _json_file_signature(path)
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def track_fsync(fd):
        events.append("fsync")
        return real_fsync(fd)

    def track_replace(src, dst):
        events.append("replace")
        return real_replace(src, dst)

    with patch("mohobot.file_store.os.fsync", side_effect=track_fsync), patch(
        "mohobot.file_store.os.replace", side_effect=track_replace
    ):
        assert await json_write_if_unchanged(path, {"synced": True}, signature)
    assert events.index("fsync") < events.index("replace")


def test_panel_dec_session_actions_require_session_key() -> None:
    from fastapi.testclient import TestClient

    from mohobot.ban.store import BanStore
    from mohobot.web_panel.app import WebPanel

    root = _tmp()
    panel = WebPanel(
        host="127.0.0.1",
        port=0,
        username="admin",
        password_hash=WebPanel._hash_password("secret123"),
        data_dir=str(root),
        config_path=str(root / "global.yaml"),
        ban_store=BanStore(root),
    )
    client = TestClient(panel._app)
    login = client.post("/api/login", json={"username": "admin", "password": "secret123"})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['token']}"}

    for action in ("dec-ban", "dec-pass"):
        for session_payload in ({}, {"session_key": None}):
            response = client.post(
                "/api/ban/operate",
                json={"data": {"action": action, "uid": "123", "time": "0", **session_payload}},
                headers=headers,
            )
            assert response.status_code == 400, (action, session_payload, response.text)
            assert "session_key" in response.text


async def main() -> None:
    await test_corrupt_ban_list_without_snapshot_fails_closed_and_preserves_file()
    await test_empty_or_invalid_record_ban_list_fails_closed()
    await test_corrupt_pass_list_ignores_exemption_but_healthy_ban_still_works()
    await test_reload_corruption_retains_last_trusted_snapshot()
    await test_write_failure_keeps_disk_and_cache_unchanged()
    await test_conditional_json_write_replace_failure_preserves_original()
    await test_directory_fsync_failure_restores_original_and_propagates()
    await test_conditional_json_write_rejects_stale_signature_and_symlink()
    await test_missing_trusted_ban_file_keeps_snapshot_and_refuses_write()
    await test_reset_rejects_corrupt_list_without_mutating_other_lists()
    await test_reset_rolls_back_prior_file_when_later_write_fails()
    await test_cleanup_compensates_when_later_file_write_fails()
    await test_expired_cleanup_compensates_when_second_changed_file_fails()
    await test_expired_cleanup_cancellation_compensates_changed_file()
    await test_redundant_cleanup_compensates_when_later_file_write_fails()
    await test_ban_store_instances_share_directory_lock()
    await test_failed_reset_compensation_is_sticky_and_fail_closed()
    await test_reset_cancellation_compensates_all_files()
    await test_transaction_marker_failure_blocks_mutation_and_survives_restart()
    await test_successful_single_write_clears_intent_marker()
    await test_content_digest_detects_same_length_rewrite_and_fsync_precedes_replace()
    await test_uncertain_single_file_rollback_marks_store_degraded()
    test_panel_dec_session_actions_require_session_key()


if __name__ == "__main__":
    asyncio.run(main())
