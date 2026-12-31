"""Regression tests for context route/path identifier contracts."""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path

import httpx
import pytest

from mohobot.context_manager import ContextManager
from mohobot.web_panel.app import WebPanel


PASSWORD = "secret123"


def _password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def _panel(tmp_path: Path, manager: ContextManager) -> WebPanel:
    config = tmp_path / "global.yaml"
    config.write_text(
        "web_panel:\n"
        "  enabled: true\n"
        "  username: admin\n"
        f"  password_hash: '{_password_hash(PASSWORD)}'\n"
        "data_dir: ./data\n",
        encoding="utf-8",
    )
    return WebPanel(
        host="127.0.0.1", port=0, username="admin",
        password_hash=_password_hash(PASSWORD), data_dir=str(tmp_path / "data"),
        config_path=str(config), context_manager=manager,
    )


async def _auth(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/login", json={"username": "admin", "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


@pytest.mark.asyncio
async def test_context_manager_rejects_path_bearing_ids_without_writes(tmp_path):
    manager = ContextManager(data_dir=str(tmp_path / "data"))
    contexts = tmp_path / "data" / "contexts"
    calls = (
        manager.capture_session("../bot", "private", "1001"),
        manager.capture_session("bot_001", "direct", "1001"),
        manager.capture_session("bot_001", "private", "../1001"),
        manager.get_session("bot_001", "private", "1001", "sess\\evil"),
    )
    for call in calls:
        with pytest.raises(ValueError):
            await call
    assert not contexts.exists()


@pytest.mark.asyncio
async def test_context_routes_reject_invalid_ids_before_manager_access(tmp_path):
    manager = ContextManager(data_dir=str(tmp_path / "data"))
    panel = _panel(tmp_path, manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver"
    ) as client:
        auth = await _auth(client)
        cases = (
            "/api/contexts/%2e%2e/private/1001",
            "/api/contexts/bot_001/direct/1001",
            "/api/contexts/bot_001/private/not-a-number",
            "/api/contexts/bot_001/private/1001/session/%2e%2e",
            "/api/contexts/bot_001/private/1001/session/sess%5Cevil",
        )
        for path in cases:
            response = await client.get(path, headers=auth)
            assert response.status_code == 400, (path, response.status_code, response.text)
    assert not (tmp_path / "data" / "contexts").exists()


@pytest.mark.asyncio
async def test_numeric_context_ids_remain_compatible(tmp_path):
    manager = ContextManager(data_dir=str(tmp_path / "data"))
    capture = await manager.capture_session("bot_001", "private", "1001")
    assert capture["id"] == "sess_main"
    assert await manager.append_context(
        "bot_001", "private", "1001", [{"role": "user", "content": "ok"}],
        session_id=capture["id"], generation=capture["generation"],
    )
    assert await manager.load_context("bot_001", "private", "1001") == [
        {"role": "user", "content": "ok"}
    ]
    group = await manager.capture_session("bot_001", "group", "2001")
    assert group["id"] == "main"


@pytest.mark.asyncio
async def test_chat_id_length_boundary_is_shared_by_manager_and_routes(tmp_path):
    manager = ContextManager(data_dir=str(tmp_path / "data"))
    one_digit = "1"
    max_digits = "9" * 20
    too_long = "9" * 21

    assert (await manager.capture_session("bot_001", "private", one_digit))["id"] == "sess_main"
    assert (await manager.capture_session("bot_001", "group", max_digits))["id"] == "main"
    with pytest.raises(ValueError, match="chat_id 无效"):
        await manager.capture_session("bot_001", "private", too_long)

    panel = _panel(tmp_path, manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app), base_url="http://testserver"
    ) as client:
        auth = await _auth(client)
        assert (await client.get(
            f"/api/contexts/bot_001/private/{one_digit}", headers=auth
        )).status_code == 200
        assert (await client.get(
            f"/api/contexts/bot_001/group/{max_digits}", headers=auth
        )).status_code == 200
        for method, path in (
            ("GET", f"/api/contexts/bot_001/private/{too_long}"),
            ("POST", f"/api/contexts/bot_001/private/{too_long}/session"),
        ):
            response = await client.request(method, path, headers=auth, json={} if method == "POST" else None)
            assert response.status_code == 400, (method, response.status_code, response.text)
            assert response.json()["detail"] == "chat_id 无效"

    assert not (tmp_path / "data" / "contexts" / "bot_001" / "private" / too_long).exists()
