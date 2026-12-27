"""Issue #228: 封禁名单损坏与原子写入回归。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch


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
    await test_conditional_json_write_rejects_stale_signature_and_symlink()
    await test_missing_trusted_ban_file_keeps_snapshot_and_refuses_write()
    await test_reset_rejects_corrupt_list_without_mutating_other_lists()
    test_panel_dec_session_actions_require_session_key()


if __name__ == "__main__":
    asyncio.run(main())
