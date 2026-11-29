"""Review submission fault injection uses only temporary SQLite/history files."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from review.app import create_app
from review.config import ReviewConfig, ReviewUser
from review.hash_password import hash_password
from review.loader import MohobotData
from review.store import ReviewStore

SK = "bot_001/private/10001"


def _entry(fp: str) -> dict:
    return {"fingerprint": fp, "role": "user", "speaker": "temporary user",
            "content": f"content {fp}", "message_id": fp.removeprefix("mid:")}


def _database_rows(path: Path) -> dict[str, list[tuple]]:
    with sqlite3.connect(path) as connection:
        return {table: connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("reviewed_entries", "abnormal_records", "review_log")}


def _client(root: Path, store: ReviewStore) -> TestClient:
    history = root / "history/bot_001/private/10001.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text("".join(json.dumps({
        "post_type": "message", "message_type": "private", "user_id": 10001,
        "self_id": 111, "time": 1700000000 + i, "message_id": name,
        "message": [{"type": "text", "data": {"text": f"content {name}"}}],
    }) + "\n" for i, name in enumerate(("A", "B"))), encoding="utf-8")
    app = create_app(ReviewConfig(users=[ReviewUser("tester", hash_password("temporary-password"))]),
                     MohobotData(root), store)
    client = TestClient(app, raise_server_exceptions=False)
    login = client.post("/api/login", json={"username": "tester", "password": "temporary-password"})
    assert login.status_code == 200
    client.headers["Authorization"] = "Bearer " + login.json()["token"]
    return client


def test_api_abnormal_failure_rolls_back_entire_submission_and_retries(tmp_path: Path):
    for failed_fp in ("mid:A", "mid:B"):
        case_path = tmp_path / failed_fp.removeprefix("mid:")
        case_path.mkdir()
        _assert_api_abnormal_failure_rolls_back_entire_submission_and_retries(case_path, failed_fp)


def _assert_api_abnormal_failure_rolls_back_entire_submission_and_retries(tmp_path: Path, failed_fp: str):
    db = tmp_path / "review.db"
    store = ReviewStore(db)
    try:
        store.judge(SK, ["mid:A"], "normal", "before")
        store._conn.execute(
            "CREATE TRIGGER fail_evidence BEFORE INSERT ON abnormal_records "
            f"WHEN NEW.fingerprint='{failed_fp}' BEGIN SELECT RAISE(ABORT, 'injected evidence failure'); END"
        )
        store._conn.commit()
        before_rows = _database_rows(db)
        before_statuses, before_counts, before_revision = store.statuses_snapshot()
        with _client(tmp_path, store) as client:
            payload = {"session_key": SK, "action": "abnormal", "fingerprints": ["mid:A", "mid:B"],
                       "tags": ["其他"], "note": "temporary evidence"}
            response = client.post("/api/review", json=payload)
            assert response.status_code == 500
            assert _database_rows(db) == before_rows
            assert not store._conn.in_transaction
            assert store.statuses_snapshot() == (before_statuses, before_counts, before_revision)
            # An unrelated later commit must not publish remnants of the failed batch.
            store.skip(SK, "another", "unrelated operation")
            assert _database_rows(db)["reviewed_entries"] == before_rows["reviewed_entries"]
            assert store.list_abnormal() == []
            store._conn.execute("DROP TRIGGER fail_evidence")
            store._conn.commit()
            old_snapshot = store.statuses_snapshot()
            retried = client.post("/api/review", json=payload)
            assert retried.status_code == 200
            assert retried.json() == {"ok": True, "action": "abnormal", "changed": 2,
                                      "remaining_unreviewed": 0}
            assert len(store.list_abnormal()) == 2
            statuses, counts, revision = store.statuses_snapshot()
            assert counts[SK] == (0, 2) and revision == old_snapshot[2] + 1
            assert statuses[SK]["mid:A"]["reviewer"] == "tester"
            assert old_snapshot[0][SK]["mid:A"]["status"] == "normal"
            assert "mid:B" not in old_snapshot[0][SK]
            logs = store.recent_log()
            assert sum(row["action"] == "rejudge" for row in logs) == 1
            assert sum(row["action"] == "judge" for row in logs) == 2
        reopened = ReviewStore(db)
        try:
            assert reopened.statuses_by_session() == statuses
            assert len(reopened.list_abnormal()) == 2
        finally:
            reopened.close()
    finally:
        store.close()


def test_normal_judgment_log_failure_rolls_back_without_later_commit(tmp_path: Path):
    store = ReviewStore(tmp_path / "review.db")
    try:
        store._conn.execute(
            "CREATE TRIGGER fail_log BEFORE INSERT ON review_log "
            "WHEN NEW.fingerprint='mid:B' BEGIN SELECT RAISE(ABORT, 'injected log failure'); END"
        )
        store._conn.commit()
        before = store.statuses_snapshot()
        with pytest.raises(sqlite3.IntegrityError, match="injected log failure"):
            store.judge(SK, ["mid:A", "mid:B"], "normal", "tester")
        assert not store._conn.in_transaction
        assert store.statuses_snapshot() == before
        store.skip(SK, "another")
        rows = _database_rows(tmp_path / "review.db")
        assert rows["reviewed_entries"] == [] and rows["abnormal_records"] == []
        assert len(rows["review_log"]) == 1
    finally:
        store.close()


def test_abnormal_commit_failure_does_not_publish_cache_or_revision(tmp_path: Path):
    db = tmp_path / "review.db"
    store = ReviewStore(db)
    try:
        store.judge(SK, ["mid:A"], "normal", "before")
        before = store.statuses_snapshot()
        before_rows = _database_rows(db)

        def deny_commit(action, arg1, _arg2, _database, _source):
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store._conn.set_authorizer(deny_commit)
        try:
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                store.judge_abnormal(SK, [_entry("mid:A"), _entry("mid:B")], [], "", "tester")
        finally:
            store._conn.set_authorizer(None)
        assert not store._conn.in_transaction
        assert _database_rows(db) == before_rows
        assert store.statuses_snapshot() == before
        assert store.judge_abnormal(SK, [_entry("mid:A"), _entry("mid:B")], [], "", "tester") == 2
        assert store.counts_by_session()[SK] == (0, 2)
    finally:
        store.close()


def test_repeated_abnormal_keeps_existing_append_evidence_semantics(tmp_path: Path):
    store = ReviewStore(tmp_path / "review.db")
    try:
        entries = [_entry("mid:A")]
        assert store.judge_abnormal(SK, entries, ["其他"], "first", "first") == 1
        before = store.statuses_snapshot()
        assert store.judge_abnormal(SK, entries, ["辱骂"], "second", "second") == 1
        # An evidence-only commit may invalidate the DB stamp, but not the verdict.
        after = store.statuses_snapshot()
        assert after[:2] == before[:2] and after[2] >= before[2]
        assert store.log_count() == 1
        assert len(store.list_abnormal()) == 2
        assert store.abnormal_by_fingerprint(SK)["mid:A"]["note"] == "second"
    finally:
        store.close()


def test_concurrent_abnormal_batches_remain_serialized_and_snapshots_immutable(tmp_path: Path):
    store = ReviewStore(tmp_path / "review.db")
    try:
        original = store.statuses_snapshot()
        start = threading.Barrier(3)

        def submit(index: int):
            start.wait(timeout=5)
            return store.judge_abnormal(SK, [_entry(f"mid:{index}A"), _entry(f"mid:{index}B")],
                                        ["其他"], str(index), f"reviewer-{index}")

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(submit, i) for i in range(2)]
            start.wait(timeout=5)
            assert [future.result(timeout=5) for future in futures] == [2, 2]
        assert store.counts_by_session()[SK] == (0, 4)
        assert len(store.list_abnormal()) == store.log_count() == 4
        assert original[0] == {} and original[1] == {}
        assert store.revision == original[2] + 2
    finally:
        store.close()
