"""Review identity follows late Bot archives and current history snapshots."""
import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_cache import (  # noqa: E402
    SCHEMA_VERSION,
    cache_entry,
    cache_version,
    set_cache_version,
    write_cache_entry,
)  # noqa: E402
from review.app import create_app
from review.config import ReviewConfig, ReviewUser
from review.hash_password import hash_password
from review.loader import MohobotData, _ROW_FIELDS
from review.store import ReviewStore


def _event(mid: str, *, bot: str = "", source: str = "llm", replies=(), at=()) -> dict:
    return {
        "post_type": "message_sent" if bot else "message", "source": source,
        "message_type": "group", "group_id": 20001, "user_id": 10001,
        "message_id": mid, "time": 1700000000, "bot_id": bot,
        "self_id": 111 if bot != "bot_002" else 222,
        "message": ([{"type": "reply", "data": {"id": x}} for x in replies]
                    + [{"type": "at", "data": {"qq": x}} for x in at]
                    + [{"type": "text", "data": {"text": "body " + mid}}]),
    }


def _write(path: Path, events: list[dict], append=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event) + "\n")


def test_late_echo_recovers_reference_in_batch_incremental_and_sidecar(tmp_path: Path) -> None:
    for legacy in (False, True):
        for source in ("auto", "llm"):
            for mode in ("batch", "append", "cold_pending", "cold_complete"):
                root = tmp_path / f"{legacy}-{source}-{mode}"
                path = root / "history" / ("bot_001/group" if legacy else "group") / "20001.jsonl"
                sk = "bot_001/group/20001" if legacy else "_merged/group/20001"
                user = _event("user", replies=("late-bot",))
                sent = _event("late-bot", bot="bot_001", source=source)
                _write(path, [user] + ([sent] if mode in {"batch", "cold_complete"} else []))
                cache = root / "loader_cache.db"
                data = MohobotData(root, cache_path=cache)
                if mode in {"append", "cold_pending"}:
                    assert data.load_entries(sk) == []
                    if mode == "cold_pending":
                        data.flush_cache()
                        data = MohobotData(root, cache_path=cache)
                    _write(path, [sent], append=True)
                rows = data.load_entries(sk)
                expected = ["user"] + (["late-bot"] if source == "llm" else [])
                assert [row["mid"] for row in rows] == expected, (legacy, source, mode)
                assert rows[0]["bot"] == "bot_001"
                data.flush_cache()
                cold = MohobotData(root, cache_path=cache)
                assert [row["mid"] for row in cold.load_entries(sk)] == expected
                assert path.read_text(encoding="utf-8").count('"message_id"') == 2


def test_late_reference_deduplicates_and_reassigns_deterministically(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    sk = "_merged/group/20001"
    user = _event("user", replies=("late-a", "late-b"))
    _write(path, [user, user])
    data = MohobotData(tmp_path, cache_path=tmp_path / "loader_cache.db")
    assert data.load_entries(sk) == []
    _write(path, [_event("late-b", bot="bot_002")], append=True)
    rows = data.load_entries(sk)
    assert [row["mid"] for row in rows] == ["user", "late-b"]
    assert rows[0]["bot"] == "bot_002"
    _write(path, [_event("late-a", bot="bot_001"), user], append=True)
    rows = data.load_entries(sk)
    assert [row["mid"] for row in rows].count("user") == 1
    assert rows[0]["bot"] == "bot_001"
    data.flush_cache()
    cold = MohobotData(tmp_path, cache_path=tmp_path / "loader_cache.db")
    assert cold.load_entries(sk)[0]["bot"] == "bot_001"


def _assert_late_reference_duplicate_preserves_first_archive_position(
    tmp_path: Path, legacy: bool, mode: str, mid: str,
) -> None:
    path = tmp_path / "history" / ("bot_001/group" if legacy else "group") / "20001.jsonl"
    sk = "bot_001/group/20001" if legacy else "_merged/group/20001"
    user = _event(mid, replies=("b", "b"))
    sent = _event("b", bot="bot_001")
    _write(path, [user, sent, user] if mode == "batch" else [user])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(tmp_path, cache_path=cache)
    if mode != "batch":
        assert data.load_entries(sk) == []
        if mode == "cold_pending":
            data.flush_cache()
            data = MohobotData(tmp_path, cache_path=cache)
        _write(path, [sent, user], append=True)
    archive = path.read_bytes()
    duplicate_position = sum(map(len, archive.splitlines(keepends=True)[:2]))
    expected = [mid, "b"] + ([""] if legacy and not mid else [])
    rows = data.load_entries(sk)
    assert [row["mid"] for row in rows] == expected
    assert rows[0]["_position"] == 0
    index = data._file_cache[str(path)]
    positions = {0} if mid else {0, duplicate_position}
    assert len(index.rows) == (2 if mid else 3)
    assert index.seen_mids == ({mid, "b"} if mid else {"b"})
    assert set(index.reference_rows) == positions
    assert index.reference_targets == {position: ((), ("b",)) for position in positions}
    assert index.reference_lookup == {("reply", "b"): positions}
    assert index.pending_references == set()
    data.flush_cache()
    rel = path.relative_to(tmp_path).as_posix()
    saved = cache_entry(cache, rel)
    cold = MohobotData(tmp_path, cache_path=cache)
    assert cold.load_entries(sk) == rows
    restored = cold._file_cache[str(path)]
    assert restored.seen_mids == index.seen_mids
    assert restored.reference_targets == index.reference_targets
    assert restored.reference_lookup == index.reference_lookup
    assert restored.pending_references == set()
    cold.flush_cache()
    assert cache_entry(cache, rel) == saved  # 只读的冷实例不改写缓存
    assert path.read_bytes() == archive


def _assert_earlier_same_mid_replaces_valid_copy_and_keeps_owner_reassignment(
    tmp_path: Path, cold: bool,
) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    sk = "_merged/group/20001"
    first = _event("u", replies=("late", "late", "last"))
    duplicate = _event("u", replies=("visible",))
    _write(path, [first, _event("visible", bot="bot_002"), duplicate])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(tmp_path, cache_path=cache)
    before = data.load_entries(sk)
    assert [row["mid"] for row in before] == ["visible", "u"]
    assert before[1]["_position"] > 0 and before[1]["bot"] == "bot_002"
    data.flush_cache()
    if cold:
        data = MohobotData(tmp_path, cache_path=cache)
    _write(path, [_event("late", bot="bot_001", source="auto")], append=True)
    rows = data.load_entries(sk)
    assert [row["mid"] for row in rows] == ["u", "visible"]
    assert rows[0]["_position"] == 0 and rows[0]["bot"] == "bot_001"
    assert before[1]["bot"] == "bot_002"  # Published snapshots remain immutable.
    index = data._file_cache[str(path)]
    assert set(index.reference_rows) == {0}
    assert index.reference_lookup == {("reply", "late"): {0}, ("reply", "last"): {0}}
    _write(path, [_event("last", bot="bot_000", source="auto"), duplicate], append=True)
    final = data.load_entries(sk)
    assert [row["mid"] for row in final] == ["u", "visible"]
    assert final[0]["_position"] == 0 and final[0]["bot"] == "bot_000"
    assert rows[0]["bot"] == "bot_001"
    assert len(index.rows) == 2 and index.seen_mids == {"u", "visible"}
    assert set(index.reference_rows) == {0} and not index.pending_references
    data.flush_cache()
    restarted = MohobotData(tmp_path, cache_path=cache)
    assert restarted.load_entries(sk) == final


def _assert_v11_late_reference_duplicate_cache_rebuilds_from_unchanged_history(
    tmp_path: Path, legacy: bool,
) -> None:
    path = tmp_path / "history" / ("bot_001/group" if legacy else "group") / "20001.jsonl"
    sk = "bot_001/group/20001" if legacy else "_merged/group/20001"
    user, sent = _event("u", replies=("b",)), _event("b", bot="bot_001")
    _write(path, [user, sent, user])
    archive = path.read_bytes()
    duplicate_position = sum(map(len, archive.splitlines(keepends=True)[:2]))
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(tmp_path, cache_path=cache)
    data.load_entries(sk)
    data.flush_cache()
    cached = cache_entry(cache, path.relative_to(tmp_path).as_posix())
    by_mid = {dict(zip(_ROW_FIELDS, row))["mid"]: row for row in cached["rows"]}
    by_mid["u"][_ROW_FIELDS.index("_position")] = duplicate_position
    cached["rows"] = [by_mid["b"], by_mid["u"]]
    cached["references"] = [[duplicate_position, [], ["b"]]]
    cached["pending_rows"] = []
    write_cache_entry(cache, cached)
    set_cache_version(cache, 11)  # The old cache already discarded the position-0 candidate.
    cold = MohobotData(tmp_path, cache_path=cache)
    rows = cold.load_entries(sk)
    assert [row["mid"] for row in rows] == ["u", "b"]
    assert rows[0]["_position"] == 0
    assert set(cold._file_cache[str(path)].reference_rows) == {0}
    cold.flush_cache()
    assert cache_version(cache) == SCHEMA_VERSION  # rebuilt in the current format
    assert path.read_bytes() == archive


def test_late_reference_duplicate_preserves_first_archive_position(tmp_path: Path) -> None:
    for legacy in (False, True):
        for mode in ("batch", "append", "cold_pending"):
            for mid in ("u", ""):
                root = tmp_path / f"{legacy}-{mode}-{bool(mid)}"
                _assert_late_reference_duplicate_preserves_first_archive_position(
                    root, legacy, mode, mid,
                )


def test_earlier_same_mid_replaces_valid_copy_and_keeps_owner_reassignment(tmp_path: Path) -> None:
    for cold in (False, True):
        _assert_earlier_same_mid_replaces_valid_copy_and_keeps_owner_reassignment(
            tmp_path / str(cold), cold,
        )


def test_v11_late_reference_duplicate_cache_rebuilds_from_unchanged_history(tmp_path: Path) -> None:
    for legacy in (False, True):
        _assert_v11_late_reference_duplicate_cache_rebuilds_from_unchanged_history(
            tmp_path / str(legacy), legacy,
        )


def test_late_owner_reassignment_does_not_scan_published_rows(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    _write(path, [_event("u", replies=("visible", "late")),
                  _event("visible", bot="bot_002", source="auto")]
           + [_event(f"old-{i}", bot="bot_002") for i in range(100)])
    data = MohobotData(tmp_path)
    assert len(data.load_entries("_merged/group/20001")) == 101
    index = data._file_cache[str(path)]

    class NoScanRows(list):
        def __iter__(self):
            raise AssertionError("late owner updates must use the accepted-row index")

        def sort(self, *args, **kwargs):
            raise AssertionError("owner-only updates do not change archive order")

    index.rows = NoScanRows(index.rows)
    _write(path, [_event("late", bot="bot_001", source="auto")], append=True)
    assert data._read_file_index(path) is index
    assert index.rows[0]["mid"] == "u" and index.rows[0]["bot"] == "bot_001"


def test_late_reference_cache_only_keeps_rendered_candidate_and_reference_ids(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    user = _event("user", replies=("late",))
    user["message"].append({"type": "json", "data": {"data": "RAW_SEGMENT_NOT_FOR_CACHE"}})
    _write(path, [user])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(tmp_path, cache_path=cache)
    assert data.load_entries("_merged/group/20001") == []
    data.flush_cache()
    cached = cache_entry(cache, "history/group/20001.jsonl")
    # Existing head/tail byte anchors are outside the new candidate cache.
    text = json.dumps({key: cached[key] for key in ("pending_rows", "references")})
    assert "RAW_SEGMENT_NOT_FOR_CACHE" not in text
    assert '"message"' not in text
    cold = MohobotData(tmp_path, cache_path=cache)
    _write(path, [_event("late", bot="bot_001", source="auto")], append=True)
    assert [row["mid"] for row in cold.load_entries("_merged/group/20001")] == ["user"]


def test_late_echo_append_does_not_reparse_old_history(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    _write(path, [_event("pending", replies=("late",))]
           + [_event(f"old-{i}", bot="bot_001") for i in range(100)])
    data = MohobotData(tmp_path)
    sk = "_merged/group/20001"
    assert len(data.load_entries(sk)) == 100
    original = data._parse_merged_line
    calls = []

    def record(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    data._parse_merged_line = record
    _write(path, [_event("late", bot="bot_001")], append=True)
    assert len(data.load_entries(sk)) == 102
    assert len(calls) == 1


def test_replaced_history_counts_match_detail_and_stats_and_cache(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "history/bot_001/private/10001.jsonl"
        sk = "bot_001/private/10001"
        _write(path, [_event("old-normal", bot="bot_001"), _event("old-abnormal", bot="bot_001")])
        data = MohobotData(tmp_path)
        store = ReviewStore(tmp_path / "review.db")
        try:
            store.judge(sk, ["mid:old-normal"], "normal", "tester")
            store.judge(sk, ["mid:old-abnormal"], "abnormal", "tester")
            cfg = ReviewConfig(users=[ReviewUser("tester", hash_password("temporary-password"))])
            app = create_app(cfg, data, store)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                login = await client.post("/api/login", json={"username": "tester", "password": "temporary-password"})
                assert login.status_code == 200
                client.headers["Authorization"] = "Bearer " + login.json()["token"]
                before = (await client.get("/api/sessions")).json()["sessions"][0]
                assert (before["normal"], before["abnormal"]) == (1, 1)
                _write(path, [_event("new", bot="bot_001")])
                listed = (await client.get("/api/sessions")).json()["sessions"][0]
                assert {key: listed[key] for key in ("total", "normal", "abnormal", "unreviewed")} == {
                    "total": 1, "normal": 0, "abnormal": 0, "unreviewed": 1,
                }
                detail = (await client.get("/api/session/bot_001/private/10001")).json()
                assert detail["abnormal_count"] == 0 and detail["unreviewed"] == 1
                assert (await client.get("/api/sessions?status=abnormal")).json()["sessions"] == []
                stats = (await client.get("/api/stats")).json()["overall"]
                assert stats == {"total": 1, "normal": 0, "abnormal": 0, "unreviewed": 1}
                # A warm unchanged request must reuse classification results.
                original = data._row_identity
                identities = []
                def counted(*args, **kwargs):
                    identities.append(True)
                    return original(*args, **kwargs)
                data._row_identity = counted
                await client.get("/api/sessions")
                assert identities == []
                data._row_identity = original
                store.judge(sk, ["mid:new"], "normal", "tester")
                normal = (await client.get("/api/sessions")).json()["sessions"][0]
                assert (normal["normal"], normal["abnormal"], normal["unreviewed"]) == (1, 0, 0)
                store.judge(sk, ["mid:new"], "abnormal", "tester")
                abnormal = (await client.get("/api/sessions")).json()["sessions"][0]
                assert (abnormal["normal"], abnormal["abnormal"], abnormal["unreviewed"]) == (0, 1, 0)
        finally:
            store.close()

    asyncio.run(run())


def test_duplicate_reference_targets_do_not_break_deduplication(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    user = _event("user", replies=("late", "late"))
    _write(path, [user, user, _event("late", bot="bot_001")])
    data = MohobotData(tmp_path)
    assert [row["mid"] for row in data.load_entries("_merged/group/20001")] == ["user", "late"]


def test_reference_candidates_are_invalidated_with_replaced_history(tmp_path: Path) -> None:
    for cold in (False, True):
        root = tmp_path / str(cold)
        path = root / "history/group/20001.jsonl"
        cache = root / "loader_cache.db"
        _write(path, [_event("old-pending", replies=("later",))])
        data = MohobotData(root, cache_path=cache)
        assert data.load_entries("_merged/group/20001") == []
        data.flush_cache()
        if cold:
            data = MohobotData(root, cache_path=cache)
        _write(path, [_event("later", bot="bot_001")])
        assert [row["mid"] for row in data.load_entries("_merged/group/20001")] == ["later"]


def test_classification_cache_tracks_values_and_exempt_current_identities(tmp_path: Path) -> None:
    path = tmp_path / "history/bot_001/private/10001.jsonl"
    sk = "bot_001/private/10001"
    _write(path, [_event("user"), _event("bot", bot="bot_001")])
    data = MohobotData(tmp_path, exempt_uids={"10001"})
    assert data.classification_counts({}, 7)[sk] == (0, 0, 1)
    normal = {sk: {"mid:user": {"status": "normal"}, "mid:bot": {"status": "normal"}}}
    assert data.classification_counts(normal, 7)[sk] == (2, 0, 0)
    abnormal = {sk: {"mid:user": {"status": "abnormal"}, "mid:bot": {"status": "normal"}}}
    assert data.classification_counts(abnormal, 7)[sk] == (1, 1, 0)
    _write(path, [_event("replacement", bot="bot_001")])
    data.list_sessions(force=True)
    assert data.classification_counts(abnormal, 7)[sk] == (0, 0, 1)
    assert data.unreviewed_counts(abnormal, 7) == {sk: 1}


def test_sessions_summary_and_counts_share_one_history_generation(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "history/group/20001.jsonl"
        _write(path, [_event("first", bot="bot_001")])
        data = MohobotData(tmp_path)
        store = ReviewStore(tmp_path / "review.db")
        original = data.list_sessions
        appended = []

        def append_after_summary(force=False):
            result = original(force)
            if force and not appended:
                _write(path, [_event("second", bot="bot_001")], append=True)
                appended.append(True)
            return result

        data.list_sessions = append_after_summary
        cfg = ReviewConfig(users=[ReviewUser("tester", hash_password("temporary-password"))])
        app = create_app(cfg, data, store)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                login = await client.post("/api/login", json={"username": "tester", "password": "temporary-password"})
                client.headers["Authorization"] = "Bearer " + login.json()["token"]
                first = (await client.get("/api/sessions")).json()["sessions"][0]
                assert appended == [True]
                assert (first["total"], first["unreviewed"]) == (1, 1), first
                second = (await client.get("/api/sessions")).json()["sessions"][0]
                assert (second["total"], second["unreviewed"]) == (2, 2)
        finally:
            store.close()

    asyncio.run(run())


def test_new_bot_message_does_not_recheck_all_existing_mentions(tmp_path: Path) -> None:
    path = tmp_path / "history/group/20001.jsonl"
    _write(path, [_event("first", bot="bot_001")]
           + [_event(f"mention-{i}", at=(111,)) for i in range(100)])
    data = MohobotData(tmp_path)
    sk = "_merged/group/20001"
    assert len(data.load_entries(sk)) == 101
    original = data._user_hits_any_bot
    calls = []

    def record(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    data._user_hits_any_bot = record
    _write(path, [_event("next", bot="bot_001")], append=True)
    assert len(data.load_entries(sk)) == 102
    assert calls == []
