"""Session input and filesystem boundary regressions; synthetic history only."""
import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from review.app import create_app
from review.config import ReviewConfig, ReviewUser
from review.hash_password import hash_password
from review.loader import MohobotData, parse_session_key
from review.store import ReviewStore


def _write(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"post_type": "message", "message_type": "private", "time": 1,
           "self_id": 111, "user_id": 222, "message_id": "synthetic-marker",
           "message": [{"type": "text", "data": {"text": "synthetic-boundary-marker"}}]}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_session_components_reject_invalid_paths_and_chat_types():
    bad = ["../private/outside", "bot/../outside", "bot/private/..",
           "bot/private/.", "bot//chat", "bot/unknown/chat", "_merged/private/chat",
           "bot\\..\\x/private/chat", "bot/private/x\\..\\y", "C:/private/chat",
           "bot/private/a\x00b", "bot/private/%2e%2e"]
    for key in bad:
        with pytest.raises(ValueError, match="session key"):
            parse_session_key(key)
    for key in ["bot_001/private/10001", "bot-legacy/group/20002", "_merged/group/20002"]:
        assert "/".join(parse_session_key(key)) == key


def test_authenticated_session_request_rejects_outside_history():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _write(root / "private" / "outside.jsonl")
        data = MohobotData(root)
        store = ReviewStore(root / "review.db")
        cfg = ReviewConfig(users=[ReviewUser("fixture", hash_password("fixture-password"))])
        try:
            with TestClient(create_app(cfg, data, store)) as client:
                assert client.get("/api/session/%2E%2E/private/outside").status_code == 401
                login = client.post("/api/login", json={"username": "fixture", "password": "fixture-password"})
                client.headers["Authorization"] = "Bearer " + login.json()["token"]
                response = client.get("/api/session/%2E%2E/private/outside")
                assert response.status_code in (400, 404), (response.status_code, response.text)
                assert "synthetic-boundary-marker" not in response.text
                for url in ["/api/session/bot/unknown/outside", "/api/session/%5C../private/outside"]:
                    assert client.get(url).status_code in (400, 404)
        finally:
            store.close()


def test_valid_merged_and_legacy_paths_remain_supported():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        data = MohobotData(root)
        for key, rel in [("bot_001/private/10001", "bot_001/private/10001.jsonl"),
                         ("bot_001/group/20002", "bot_001/group/20002.jsonl"),
                         ("_merged/group/20002", "group/20002.jsonl")]:
            assert data.history_path(key) == root / "history" / rel


def test_symlinked_history_file_cannot_escape_root_or_poison_cache():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "data"
        outside = Path(td) / "outside.jsonl"
        _write(outside)
        link = root / "history" / "bot_001" / "private" / "10001.jsonl"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        data = MohobotData(root)
        assert data.list_sessions(force=True) == []
        with pytest.raises(ValueError, match="history"):
            data.history_path("bot_001/private/10001")
        assert not data._file_cache


def test_symlinked_merged_file_cannot_escape_root():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "data"
        outside = Path(td) / "outside.jsonl"
        _write(outside)
        link = root / "history" / "group" / "20002.jsonl"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        data = MohobotData(root)
        assert data.list_sessions(force=True) == []
        with pytest.raises(ValueError, match="history"):
            data.history_path("_merged/group/20002")