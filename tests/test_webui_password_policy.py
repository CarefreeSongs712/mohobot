"""主管理面板密码长度策略回归。"""

import sys
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.web_panel.app import WebPanel


@pytest.mark.asyncio
async def test_main_panel_rejects_passwords_shorter_than_six_codepoints(tmp_path: Path) -> None:
    old_hash = WebPanel._hash_password("valid-old-password")
    panel = WebPanel(
        username="admin",
        password_hash=old_hash,
        data_dir=str(tmp_path / "data"),
        config_path=str(tmp_path / "global.yaml"),
    )
    token = "test-token"
    panel._tokens[token] = time.time() + 60

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel._app),
        base_url="http://testserver",
    ) as client:
        response = await client.put(
            "/api/settings/password",
            headers={"Authorization": f"Bearer {token}"},
            json={"old_password": "valid-old-password", "new_password": "12345"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "新密码至少需要 6 个字符"
    assert panel._password_hash == old_hash
    assert token in panel._tokens


def test_password_change_frontend_uses_codepoint_length_check() -> None:
    html_path = Path(__file__).resolve().parent.parent / "mohobot" / "web_panel" / "static" / "index.html"
    source = html_path.read_text(encoding="utf-8")
    assert "Array.from(newPwd).length < 6" in source
