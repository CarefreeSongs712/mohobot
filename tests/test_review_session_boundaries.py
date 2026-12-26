"""Session input and filesystem boundary regressions; synthetic history only."""
import json
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_cache import (  # noqa: E402
    cache_entry,
    cache_files,
    set_cache_version,
    write_cache_entry,
)
from review.app import create_app
from review.config import ReviewConfig, ReviewUser
from review.hash_password import hash_password
from review.loader import MohobotData, _ROW_FIELDS, parse_session_key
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


def _cached_history_fixture(root: Path, cache: Path):
    sessions = {
        "bot_001/private/10001": "history/bot_001/private/10001.jsonl",
        "bot_legacy/group/20003": "history/bot_legacy/group/20003.jsonl",
        "_merged/group/20002": "history/group/20002.jsonl",
    }
    data = MohobotData(root, cache_path=cache)
    try:
        for number, (sk, rel) in enumerate(sessions.items(), 1):
            path = root / rel
            _write(path)
            row = json.loads(path.read_text(encoding="utf-8"))
            row["message_id"] = f"valid-cache-{number}"
            row["message"][0]["data"]["text"] = f"valid-cache-content-{number}"
            if "/group/" in sk:
                row.update(post_type="message_sent", message_type="group",
                           bot_id="bot_legacy", source="llm")
            path.write_text(json.dumps(row) + "\n", encoding="utf-8")
            assert len(data.load_entries(sk)) == 1
        data.flush_cache()
        return sessions, {rel: cache_entry(cache, rel) for rel in sessions.values()}
    finally:
        data.flush_cache()


def test_legacy_v10_sidecar_cannot_return_outside_history_rows(tmp_path: Path):
    root, cache = tmp_path / "data", tmp_path / "loader_cache.db"
    sessions, entries = _cached_history_fixture(root, cache)
    outside = root / "private" / "outside.jsonl"
    _write(outside)
    outside_bytes = outside.read_bytes()
    item = deepcopy(entries[sessions["bot_001/private/10001"]])
    item["path"] = "private/outside.jsonl"
    item["rows"][0][_ROW_FIELDS.index("text")] = "fixture-cache-residue"
    write_cache_entry(cache, item)

    # 当前版本: 落在 history 目录之外的条目被丢弃, 其行不会进入面板
    probe = MohobotData(root, cache_path=cache)
    try:
        assert probe.search_content("fixture-cache-residue") == []
        assert str(outside) not in probe._file_cache
        assert set(cache_files(cache)) == set(sessions.values())
    finally:
        probe.flush_cache()

    set_cache_version(cache, 10)  # 旧版本缓存: 整库作废, 从 history 重建
    data = MohobotData(root, cache_path=cache, exempt_uids=[222])
    try:
        assert data.search_content("fixture-cache-residue") == []
        for sk in sessions:
            assert len(data.load_entries(sk)) == 1
        assert str(outside) not in data._file_cache
        assert {entry["session_key"] for entry in data.list_sessions(force=True)} == {
            "bot_001/private/10001", "_merged/group/20002",
        }
        assert data.unreviewed_counts({}) == {
            "bot_legacy/group/20003": 1, "_merged/group/20002": 1,
        }
        assert data.exempt_pending_counts({}) == {"bot_001/private/10001": 1}
        data.flush_cache()
        assert set(cache_files(cache)) == set(sessions.values())
        assert outside.read_bytes() == outside_bytes
    finally:
        data.flush_cache()
    restarted = MohobotData(root, cache_path=cache)
    try:
        assert restarted.search_content("fixture-cache-residue") == []
        assert len(restarted.search_content("valid-cache-content")) == 3
    finally:
        restarted.flush_cache()


def test_current_sidecar_keeps_only_canonical_history_layouts(tmp_path: Path):
    root, cache = tmp_path / "data", tmp_path / "loader_cache.db"
    sessions, entries = _cached_history_fixture(root, cache)
    expected = {str(root / rel) for rel in sessions.values()}
    history_bytes = {rel: (root / rel).read_bytes() for rel in sessions.values()}
    template = entries[sessions["bot_001/private/10001"]]
    invalid = [
        "private/outside.jsonl", "history-extra/bot_001/private/10001.jsonl",
        "history/bot_001/unknown/10001.jsonl", "history/group/nested/20002.jsonl",
        "history/_merged/private/10001.jsonl", "history/_merged/group/20002.jsonl",
        "history/bot_001/private/.jsonl", "history/bot_001/private/../10001.jsonl",
        "history/bot_001/private/10001.txt", "history\\bot_001\\private\\10001.jsonl",
        str((root / sessions["bot_001/private/10001"]).resolve()),
    ]
    for rel in invalid:
        write_cache_entry(cache, {**template, "path": rel})

    data = MohobotData(root, cache_path=cache)
    try:
        data._ensure_cache_loaded()
        assert set(data._file_cache) == expected
        assert set(cache_files(cache)) == set(sessions.values())
        with patch.object(data, "_parse_line", side_effect=AssertionError("valid cache reparsed")),                 patch.object(data, "_parse_merged_line", side_effect=AssertionError("valid cache reparsed")):
            for sk in sessions:
                assert len(data.load_entries(sk)) == 1
        data.flush_cache()
        assert set(cache_files(cache)) == set(sessions.values())
        assert all((root / rel).read_bytes() == raw for rel, raw in history_bytes.items())
    finally:
        data.flush_cache()
    restarted = MohobotData(root, cache_path=cache)
    try:
        restarted._ensure_cache_loaded()
        assert set(restarted._file_cache) == expected
    finally:
        restarted.flush_cache()
