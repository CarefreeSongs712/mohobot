"""Regressions for safe /api/data/restore handling of ban backups."""

import asyncio
import hashlib
import io
import json
import secrets
import sys
import zipfile
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.ban.store import BanStore
from mohobot.web_panel.app import WebPanel


PASSWORD = "secret123"


def _password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def _archive(files: dict[str, str]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


def _panel(tmp_path: Path, store: BanStore) -> WebPanel:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "global.yaml"
    config.write_text("data_dir: ./data\n", encoding="utf-8")
    return WebPanel(
        host="127.0.0.1", port=0, username="admin",
        password_hash=_password_hash(PASSWORD), data_dir=str(data_dir),
        config_path=str(config), ban_store=store,
    )


async def _login(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post("/api/login", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


async def _restore(client: httpx.AsyncClient, auth: dict[str, str], payload: bytes):
    return await client.post(
        "/api/data/restore",
        files={"file": ("backup.zip", payload, "application/zip")},
        data={"password": PASSWORD, "scope": json.dumps({"bots": "all", "dirs": ["ban"]})},
        headers=auth,
    )


def _write_ban_file(store: BanStore, records: dict[str, list[dict]]) -> None:
    store.banlist_path.parent.mkdir(parents=True, exist_ok=True)
    store.banlist_path.write_text(json.dumps(records), encoding="utf-8")


def _ban_archive(records: dict[str, list[dict]]) -> bytes:
    return _archive({"ban/ban_list.json": json.dumps(records)})


@pytest.mark.asyncio
async def test_restore_rejects_ban_scope_without_canonical_file(tmp_path):
    store = BanStore(tmp_path / "data", cache_ttl=0)
    store._degraded_marker.write_text("state=active\n", encoding="utf-8")
    panel = _panel(tmp_path, store)
    payload = _archive({"ban/auxiliary.json": "{}"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)
    assert response.status_code == 400, response.text
    assert store._marker_state() == "active"
    assert store._transaction_degraded is False


@pytest.mark.asyncio
async def test_ban_restore_without_ban_store_completes(tmp_path):
    panel = _panel(tmp_path, None)
    payload = _ban_archive({"group:1": [{"uid": "new", "time": 0, "reason": "restored"}]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)
    assert response.status_code == 200, response.text
    restored = tmp_path / "data" / "ban" / "ban_list.json"
    assert json.loads(restored.read_text(encoding="utf-8")) == {
        "group:1": [{"uid": "new", "time": 0, "reason": "restored"}]
    }


@pytest.mark.asyncio
async def test_valid_restore_clears_sticky_marker_and_allows_writes(tmp_path):
    root = tmp_path / "data"
    store = BanStore(root, cache_ttl=0)
    store._degraded_marker.write_text("state=active\n", encoding="utf-8")
    store._transaction_degraded = True
    panel = _panel(tmp_path, store)
    payload = _ban_archive({"group:1": [{"uid": "new", "time": 0, "reason": "restored"}]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)
    assert response.status_code == 200, response.text
    assert store._marker_state() == "healthy"
    assert store._transaction_degraded is False
    assert await store.is_banned("group:1", "new") == (True, "restored")
    assert await store.upsert("ban", "next", session_key="group:1") is True


@pytest.mark.asyncio
async def test_http_restore_cleans_orphan_marker_temps_and_keeps_unrelated_user_unbanned(tmp_path):
    root = tmp_path / "data"
    store = BanStore(root, cache_ttl=0)
    _write_ban_file(store, {
        "group:1": [{"uid": "old", "time": 0, "reason": "before restore"}],
    })
    orphan = root / ".ban-transaction-active-orphan.tmp"
    orphan.write_text("incomplete marker", encoding="utf-8")
    payload = _ban_archive({
        "group:1": [{"uid": "new", "time": 0, "reason": "restored"}],
    })
    panel = _panel(tmp_path, store)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)

    assert response.status_code == 200, response.text
    assert not orphan.exists()
    assert store._marker_state() == "healthy"
    assert not store._marker_blocks_access()
    assert await store.is_banned("group:1", "new") == (True, "restored")
    assert await store.is_banned("group:1", "old") == (False, None)
    assert await store.upsert("ban", "next", session_key="group:1") is True
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "old") == (False, None)


@pytest.mark.asyncio
async def test_http_restore_orphan_marker_cleanup_failure_returns_500_and_fails_closed(
    tmp_path, monkeypatch,
):
    root = tmp_path / "data"
    store = BanStore(root, cache_ttl=0)
    _write_ban_file(store, {
        "group:1": [{"uid": "old", "time": 0, "reason": "keep"}],
    })
    original_bytes = store.banlist_path.read_bytes()
    orphan = root / ".ban-transaction-state-orphan.tmp"
    orphan.write_text("incomplete marker", encoding="utf-8")
    panel = _panel(tmp_path, store)
    payload = _ban_archive({
        "group:1": [{"uid": "new", "time": 0, "reason": "must not restore"}],
    })
    real_unlink = Path.unlink

    def fail_orphan_cleanup(path, *args, **kwargs):
        if path == orphan:
            raise PermissionError("sharing violation while cleaning orphan marker")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_orphan_cleanup)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)

    assert response.status_code == 500, response.text
    assert orphan.exists()
    assert store.banlist_path.read_bytes() == original_bytes
    assert store._transaction_active is False
    assert store._transaction_degraded is True
    assert store._marker_state() is None
    assert store._active_marker.is_file()
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "old") == (
        True, "封禁名单损坏，已安全降级拦截"
    )
    assert await restarted.is_banned("group:1", "new") == (
        True, "封禁名单损坏，已安全降级拦截"
    )


@pytest.mark.asyncio
async def test_restore_rejects_nested_canonical_ban_file_before_replacement(tmp_path):
    store = BanStore(tmp_path / "data", cache_ttl=0)
    original = {"group:1": [{"uid": "old", "time": 0, "reason": "keep"}]}
    _write_ban_file(store, original)
    original_bytes = store.banlist_path.read_bytes()
    panel = _panel(tmp_path, store)
    payload = _archive({"ban/nested/ban_list.json": json.dumps(
        {"group:1": [{"uid": "new", "time": 0, "reason": "nested"}]}
    )})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)
    assert response.status_code == 400, response.text
    assert store.banlist_path.read_bytes() == original_bytes
    assert store._marker_state() is None


@pytest.mark.asyncio
async def test_cleanup_failure_leaves_durable_marker_and_restart_fails_closed(tmp_path):
    root = tmp_path / "data"
    store = BanStore(root, cache_ttl=0)
    await store.upsert("ban", "old", session_key="group:1", reason="keep")
    _panel(tmp_path, store)

    async def fail_after_partial_delete():
        store.banlist_path.unlink()
        raise OSError("simulated partial cleanup")

    with pytest.raises(OSError):
        await store.synchronize_external_update(fail_after_partial_delete)
    assert store._marker_state() == "active"
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "old") == (
        True, "封禁名单损坏，已安全降级拦截"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_name", [
    ".transaction-degraded",
    ".transaction-degraded.tmp",
    ".TRANSACTION-DEGRADED",
    ".TRANSACTION-DEGRADED.TMP",
])
async def test_restore_rejects_reserved_transaction_markers_in_backup(tmp_path, marker_name):
    case_dir = tmp_path / marker_name.replace(".", "_")
    store = BanStore(case_dir / "data", cache_ttl=0)
    original = {"group:1": [{"uid": "old", "time": 0, "reason": "keep"}]}
    _write_ban_file(store, original)
    before = store.banlist_path.read_bytes()
    panel = _panel(case_dir, store)
    payload = _archive({
        "ban/ban_list.json": json.dumps({"group:1": [{"uid": "new"}]}),
        f"ban/{marker_name}": "state=degraded\\n",
    })
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)
    assert response.status_code == 400, response.text
    assert "事务状态标记" in response.text
    assert store.banlist_path.read_bytes() == before
    assert store._marker_state() is None


@pytest.mark.parametrize("failure", ["healthy_replace", "active_unlink", "restore_fsync"])
async def test_restore_commit_failure_compensates_ban_tree_and_keeps_marker(tmp_path, monkeypatch, failure):
    import os
    import stat

    root = tmp_path / "data"
    store = BanStore(root, cache_ttl=0)
    _write_ban_file(store, {"group:1": [{"uid": "old", "time": 0, "reason": "keep"}]})
    store.passall_list_path.write_bytes(b"[]\n")
    paths = (store.banlist_path, store.banall_list_path, store.passlist_path, store.passall_list_path)
    before = [path.read_bytes() if path.exists() else None for path in paths]
    panel = _panel(tmp_path, store)
    payload = _ban_archive({"group:1": [{"uid": "new", "time": 0, "reason": "replace"}]})
    failed = False
    synchronized = []
    real_tree = store._fsync_tree

    def sync_tree(path):
        real_tree(path)
        synchronized.append(store.banlist_path.read_bytes())

    monkeypatch.setattr(store, "_fsync_tree", sync_tree)
    if failure == "healthy_replace":
        real_replace = os.replace

        def replace(src, dst):
            nonlocal failed
            if dst == store._degraded_marker and Path(src).read_text(encoding="utf-8").startswith("state=healthy\n"):
                failed = True
                raise OSError("cannot publish healthy journal")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", replace)
    elif failure == "active_unlink":
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            nonlocal failed
            if path == store._active_marker:
                failed = True
                raise OSError("cannot clear active journal")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
    else:
        track_tree = store._fsync_tree
        real_fsync = os.fsync

        def sync_file(fd):
            nonlocal failed
            if stat.S_ISREG(os.fstat(fd).st_mode):
                failed = True
                raise OSError("cannot sync restored file")
            return real_fsync(fd)

        def fail_first_tree_sync(path):
            if failed:
                track_tree(path)
            else:
                with monkeypatch.context() as patch_tree:
                    patch_tree.setattr(os, "fsync", sync_file)
                    track_tree(path)

        monkeypatch.setattr(store, "_fsync_tree", fail_first_tree_sync)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        response = await _restore(client, auth, payload)

    assert failed, failure
    assert response.status_code == 500, response.text
    assert [path.read_bytes() if path.exists() else None for path in paths] == before
    assert synchronized and synchronized[-1] == before[0]
    assert store._active_marker.is_file()
    assert store._transaction_degraded is True
    restarted = BanStore(root, cache_ttl=0)
    assert await restarted.is_banned("group:1", "unknown") == (
        True, "封禁名单损坏，已安全降级拦截"
    )


def test_fsync_tree_flushes_each_regular_file(tmp_path, monkeypatch):
    import os
    import stat

    store = BanStore(tmp_path / "data", cache_ttl=0)
    root = tmp_path / "tree"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "first").write_bytes(b"one")
    (nested / "second").write_bytes(b"two!")
    real_fsync = os.fsync
    synced_sizes = []

    def record_sync(fd):
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            synced_sizes.append(info.st_size)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_sync)
    store._fsync_tree(root)
    assert sorted(synced_sizes) == [3, 4]


async def test_marker_parser_rejects_conflicts_and_invalid_utf8(tmp_path):
    store = BanStore(tmp_path / "data", cache_ttl=0)
    marker = store._degraded_marker
    marker.write_text("state=healthy\nstate=active\n", encoding="utf-8")
    assert store._marker_state() == "unknown"
    marker.write_bytes(b"\xff")
    assert store._marker_state() == "unknown"


async def test_restore_rejects_invalid_ban_payload_before_replacement(tmp_path):
    store = BanStore(tmp_path / "data", cache_ttl=3600)
    original = {"group:1": [{"uid": "old", "time": 0, "reason": "keep"}]}
    _write_ban_file(store, original)
    original_bytes = store.banlist_path.read_bytes()
    panel = _panel(tmp_path, store)

    bad_payloads = {
        "invalid JSON": _archive({"ban/ban_list.json": "{"}),
        "invalid root type": _archive({"ban/ban_list.json": "[]"}),
        "invalid records": _ban_archive({"group:1": [{"uid": "new", "time": True}]}),
        "invalid session value": _ban_archive({"group:1": "not-a-list"}),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        for label, payload in bad_payloads.items():
            response = await _restore(client, auth, payload)
            assert response.status_code == 400, f"{label}: {response.text}"
            assert store.banlist_path.read_bytes() == original_bytes, label


@pytest.mark.asyncio
async def test_restore_serializes_replacement_and_cache_refresh_under_ban_lock(tmp_path):
    store = BanStore(tmp_path / "data", cache_ttl=3600)
    _write_ban_file(store, {"group:1": [{"uid": "old", "time": 0, "reason": "old"}]})
    assert await store.is_banned("group:1", "old") == (True, "old")
    original_bytes = store.banlist_path.read_bytes()
    panel = _panel(tmp_path, store)
    payload = _ban_archive({"group:1": [{"uid": "new", "time": 0, "reason": "new"}]})
    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()
    load_all = store._load_all

    async def gated_load_all():
        refresh_started.set()
        await finish_refresh.wait()
        await load_all()

    store._load_all = gated_load_all
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
    ) as client:
        auth = await _login(client)
        async with store._lock:
            task = asyncio.create_task(_restore(client, auth, payload))
            await asyncio.sleep(0.05)
            assert not task.done(), "restore must wait for the BanStore lock"
            assert store.banlist_path.read_bytes() == original_bytes, (
                "ban files must not be replaced before acquiring the BanStore lock"
            )

        await asyncio.wait_for(refresh_started.wait(), timeout=5)
        assert json.loads(store.banlist_path.read_text(encoding="utf-8"))["group:1"][0]["uid"] == "new"
        concurrent_read = asyncio.create_task(store.is_banned("group:1", "old"))
        await asyncio.sleep(0.05)
        assert not concurrent_read.done(), "BanStore lock must remain held until cache refresh finishes"
        finish_refresh.set()
        response = await asyncio.wait_for(task, timeout=5)
        assert response.status_code == 200, response.text
        assert await concurrent_read == (False, None)

    assert await store.is_banned("group:1", "old") == (False, None)
    assert await store.is_banned("group:1", "new") == (True, "new")


@pytest.mark.asyncio
async def test_restore_returns_failure_when_ban_cache_refresh_fails(tmp_path):
    payload = _ban_archive({"group:1": [{"uid": "new", "time": 0, "reason": "new"}]})
    for refresh_failure in ("exception", "false-result"):
        case_dir = tmp_path / refresh_failure
        store = BanStore(case_dir / "data", cache_ttl=3600)
        _write_ban_file(store, {"group:1": [{"uid": "old", "time": 0, "reason": "old"}]})
        panel = _panel(case_dir, store)

        async def fail_refresh():
            if refresh_failure == "exception":
                raise RuntimeError("simulated cache refresh failure")
            store._file_health[store.banlist_path] = False

        store._load_all = fail_refresh
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver",
        ) as client:
            auth = await _login(client)
            response = await _restore(client, auth, payload)

        assert response.status_code == 500, response.text
        if refresh_failure == "exception":
            assert "simulated cache refresh failure" in response.text
        else:
            assert "恢复后的封禁名单未通过校验" in response.text
        assert json.loads(store.banlist_path.read_text(encoding="utf-8")) == {
            "group:1": [{"uid": "old", "time": 0, "reason": "old"}],
        }
