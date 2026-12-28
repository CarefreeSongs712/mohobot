"""主管理面板密码长度与 Unicode 输入策略回归。"""

import json
import sys
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.models.config import GlobalConfig
from mohobot.web_panel.app import WebPanel


OLD_PASSWORD = "valid-old-password"


def _make_panel(tmp_path: Path) -> tuple[WebPanel, Path]:
    config_path = tmp_path / "global.yaml"
    cfg = GlobalConfig()
    cfg.web_panel.password_hash = WebPanel._hash_password(OLD_PASSWORD)
    cfg.save(config_path)
    panel = WebPanel(
        username="admin",
        password_hash=cfg.web_panel.password_hash,
        data_dir=str(tmp_path / "data"),
        config_path=str(config_path),
    )
    return panel, config_path


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_main_panel_rejects_passwords_shorter_than_six_codepoints(tmp_path: Path) -> None:
    panel, config_path = _make_panel(tmp_path)
    old_hash = panel._password_hash
    token = "test-token"
    panel._tokens[token] = time.time() + 60

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers=_auth(token),
            json={"old_password": OLD_PASSWORD, "new_password": "12345"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "新密码至少需要 6 个字符"
    assert panel._password_hash == old_hash
    assert GlobalConfig.load(config_path).web_panel.password_hash == old_hash
    assert token in panel._tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("new_password", ["\ud800" * 6, "\ud800" + "a" * 5])
async def test_main_panel_rejects_unpaired_surrogates_without_mutation(
    tmp_path: Path, new_password: str
) -> None:
    panel, config_path = _make_panel(tmp_path)
    old_hash = panel._password_hash
    token = "test-token"
    panel._tokens[token] = time.time() + 60
    raw_body = json.dumps(
        {"old_password": OLD_PASSWORD, "new_password": new_password},
        ensure_ascii=True,
    ).encode("ascii")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers={**_auth(token), "Content-Type": "application/json"},
            content=raw_body,
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "新密码包含无效的 Unicode 字符"
    assert panel._password_hash == old_hash
    assert GlobalConfig.load(config_path).web_panel.password_hash == old_hash
    assert token in panel._tokens


@pytest.mark.asyncio
async def test_main_panel_accepts_six_codepoints_and_invalidates_existing_tokens(tmp_path: Path) -> None:
    panel, config_path = _make_panel(tmp_path)
    token_a = "token-a"
    token_b = "token-b"
    panel._tokens[token_a] = time.time() + 60
    panel._tokens[token_b] = time.time() + 60

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers=_auth(token_a),
            json={"old_password": OLD_PASSWORD, "new_password": "123456"},
        )
        old_token_response = await client.get("/api/health", headers=_auth(token_b))
        old_login = await client.post(
            "/api/login", json={"username": "admin", "password": OLD_PASSWORD}
        )
        new_login = await client.post(
            "/api/login", json={"username": "admin", "password": "123456"}
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert WebPanel._verify_password("123456", panel._password_hash)
    assert not WebPanel._verify_password(OLD_PASSWORD, panel._password_hash)
    assert GlobalConfig.load(config_path).web_panel.password_hash == panel._password_hash
    assert token_a not in panel._tokens
    assert token_b not in panel._tokens
    assert old_token_response.status_code == 401
    assert old_login.status_code == 401
    assert new_login.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_password", "expected_status"),
    [
        ("😀" * 5, 400),
        ("😀" * 6, 200),
        ("e\u0301" * 2, 400),
        ("e\u0301" * 3, 200),
    ],
)
async def test_main_panel_unicode_codepoint_boundaries(
    tmp_path: Path, new_password: str, expected_status: int
) -> None:
    panel, _ = _make_panel(tmp_path)
    token = "test-token"
    panel._tokens[token] = time.time() + 60

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers=_auth(token),
            json={"old_password": OLD_PASSWORD, "new_password": new_password},
        )

    assert response.status_code == expected_status
    if expected_status == 200:
        assert WebPanel._verify_password(new_password, panel._password_hash)
    else:
        assert response.json()["detail"] == "新密码至少需要 6 个字符"


@pytest.mark.asyncio
async def test_main_panel_blank_password_policy_is_codepoint_only(tmp_path: Path) -> None:
    panel, _ = _make_panel(tmp_path)
    token = "test-token"
    panel._tokens[token] = time.time() + 60

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers=_auth(token),
            json={"old_password": OLD_PASSWORD, "new_password": " " * 6},
        )

    assert response.status_code == 200
    assert WebPanel._verify_password(" " * 6, panel._password_hash)


def test_password_change_frontend_uses_codepoint_length_check() -> None:
    html_path = Path(__file__).resolve().parent.parent / "mohobot" / "web_panel" / "static" / "index.html"
    source = html_path.read_text(encoding="utf-8")
    assert "Array.from(newPwd).length < 6" in source
