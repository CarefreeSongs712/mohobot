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
