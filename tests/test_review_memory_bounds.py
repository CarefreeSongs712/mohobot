"""Review loader memory bounds (issue #236): rows load on demand and get evicted.

Session list, classification counts and search rely only on each file's resident
summary; rows are loaded when a session is opened or new bytes are parsed, and
evicted once the hot budget is exceeded. Every assertion compares a budgeted
instance against an instance that keeps everything in memory, and checks the
summary-driven counts against plain row iteration. Synthetic history only.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_cache import cache_entry, cache_files, cache_version  # noqa: E402
from review.cache_store import SCHEMA_VERSION  # noqa: E402
from review.loader import (  # noqa: E402
    MohobotData,
    content_fingerprint,
    entry_identity,
)
from review.main import _drop_legacy_sidecar  # noqa: E402

ADMIN = "90001"
BOTS = {"bot_001": "111", "bot_002": "222", "bot_003": "333"}
BASE = 1_700_000_000
EXEMPT = {ADMIN}
PRIVATE = "bot_002/private/2000002"
GROUP = "_merged/group/1000002"
QUERIES = (
    (" needle-alpha ", "", ""), ("NEEDLE-beta", "", "group"),
    ("no-mid-message", "", "private"), ("引用路人", "bot_001", ""),
    ("@ 提问", "bot_002", "group"), ("引用 bot", "bot_001", "group"),
    ("不存在的词", "", ""),
)


def _append(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def _text(value: str) -> list[dict]:
    return [{"type": "text", "data": {"text": value}}]


def _user(mid: str, uid: str, text: str, time: int, *, message=None, group=None) -> dict:
    event = {
        "post_type": "message", "message_type": "group" if group else "private",
        "time": time, "self_id": 111, "user_id": uid, "message_id": mid,
        "sender": {"nickname": f"昵称{uid}", "card": f"成员{uid}"},
        "message": message if message is not None else _text(text),
    }
    if group:
        event["group_id"] = group
    return event


def _sent(mid: str, bot: str, text: str, time: int, *, group=None) -> dict:
    event = {
        "post_type": "message_sent", "message_type": "group" if group else "private",
        "time": time, "self_id": int(BOTS[bot]), "user_id": 0, "message_id": mid,
        "bot_id": bot, "source": "llm", "sender": {"nickname": bot},
        "message": _text(text),
    }
    if group:
        event["group_id"] = group
    return event


def _build(root: Path) -> None:
    """12 private chats (3 bots x 4) and 3 merged groups with pending references.

    Private files mix ordinary users, an exempt admin and a message_id-less row
    that is archived twice (same content fingerprint). Group files contain bot
    messages from two bots, @ and reply hits, replies to other members that never
    resolve (pending forever), a duplicated message_id-less @-mention (listed
    once) and plain messages that are not admitted at all. The largest file
    holds 120 hot rows (100 published + 20 pending).
    """
    for bot, qq in BOTS.items():
        (root / "bots" / bot).mkdir(parents=True)
        (root / "bots" / bot / "config.json").write_text(
            json.dumps({"nickname": bot.upper(), "qq": qq}), encoding="utf-8",
        )
    for b, bot in enumerate(BOTS, 1):
        for c in range(4):
            events = []
            for r in range(20 + 3 * c):
                uid = ADMIN if r % 10 == 5 else str(3_000_000 + c)
                text = "NEEDLE-BETA 私聊" if r % 4 == 2 else f"needle-alpha 私聊消息 {r}"
                events.append(_user(f"p{b}{c}-{r}", uid, text, BASE + r * 10))
                events.append(_sent(f"pb{b}{c}-{r}", bot, f"bot 回复 {r}", BASE + r * 10 + 5))
            no_mid = _user("", str(3_000_000 + c), "no-mid-message 私聊", BASE + 999)
            events += [no_mid, dict(no_mid)]
            _append(root / "history" / bot / "private" / f"{2_000_000 + c}.jsonl", events)
    for g in range(3):
        gid = str(1_000_000 + g)
        events = []
        for r in range(12 + 4 * g):
            events.append(_sent(f"g{g}a-{r}", "bot_001", f"群回复 needle-alpha {r}",
                                BASE + r * 10, group=gid))
            if r % 2 == 0:
                events.append(_sent(f"g{g}b-{r}", "bot_002", f"群回复 NEEDLE-BETA {r}",
                                    BASE + r * 10 + 1, group=gid))
            uid = ADMIN if r % 6 == 0 else str(4_000_000 + r)
            events.append(_user(f"g{g}at-{r}", uid, f"@ 提问 {r}", BASE + r * 10 + 2, group=gid,
                                message=[{"type": "at", "data": {"qq": BOTS["bot_001"]}}]
                                + _text(f"@ 提问 {r}")))
            if r % 2 == 0:
                events.append(_user(f"g{g}rp-{r}", str(4_000_000 + r), f"引用 bot {r}",
                                    BASE + r * 10 + 3, group=gid,
                                    message=[{"type": "reply", "data": {"id": f"g{g}b-{r}"}}]
                                    + _text(f"引用 bot {r}")))
            # Replies to another member's message: tracked as pending, never resolved.
            events.append(_user(f"g{g}pd-{r}", str(4_000_000 + r), f"引用路人 {r}",
                                BASE + r * 10 + 4, group=gid,
                                message=[{"type": "reply", "data": {"id": f"g{g}at-{r}"}}]
                                + _text(f"引用路人 {r}")))
            # A message_id-less row that @-mentions the bot, archived twice: both
            # copies are published and the merged view deduplicates them.
            no_mid = _user("", str(4_000_000 + r), "no-mid-message 群", BASE + r * 10 + 6, group=gid,
                           message=[{"type": "at", "data": {"qq": BOTS["bot_001"]}}]
                           + _text("no-mid-message 群"))
            events += [no_mid, dict(no_mid)]
            events.append(_user(f"g{g}pl-{r}", str(4_000_000 + r), f"普通聊天 {r}",
                                BASE + r * 10 + 7, group=gid))
        _append(root / "history" / "group" / f"{gid}.jsonl", events)


def _identity(sk: str, row: dict) -> str:
    return entry_identity(
        row["mid"],
        content_fingerprint(sk, row["kind"], row["time"], row["text"]),
    )


def _judgements(root: Path) -> dict[str, dict[str, dict]]:
    """Review statuses over every session: normal / abnormal / a verdict outside every bucket."""
    reference = MohobotData(root, exempt_uids=EXEMPT)
    statuses: dict[str, dict[str, dict]] = {}
    for index, session in enumerate(reference.list_sessions(force=True)):
        sk = session["session_key"]
        for order, row in enumerate(reference.filtered_rows(sk)):
            bucket = (index * 7 + order) % 9
            if bucket in (0, 1, 2):
                status = ("normal", "abnormal", "skipped")[bucket]
                statuses.setdefault(sk, {})[_identity(sk, row)] = {"status": status}
    return statuses


def _abnormal_map(statuses: dict[str, dict[str, dict]]) -> dict[str, dict]:
    return {
        sk: {identity: {"id": number, "tags": ["其他"], "note": ""}
             for number, identity in enumerate(states, 1)
             if states[identity]["status"] == "abnormal"}
        for sk, states in statuses.items()
    }


def _hot(data: MohobotData) -> tuple[int, int]:
    """(rows held in memory, loaded files)."""
    loaded = [idx for idx in data._file_cache.values() if idx.loaded]
    return (sum(len(idx.rows) + len(idx.pending_references) for idx in loaded), len(loaded))


def _page(data: MohobotData, sk: str, statuses, abnormal, page: int) -> tuple:
    result = data.page_entries(sk, statuses.get(sk, {}), abnormal.get(sk, {}), page, 5)
    return (result["total"], result["unreviewed"], result["abnormal_count"],
            tuple(result["abnormal_pages"]), result["pages"],
            tuple((e["fingerprint"], e["status"], bool(e["abnormal"])) for e in result["entries"]))


def _hits(data: MohobotData, query: str, bot: str, chat_type: str) -> list[tuple]:
    return [
        (r["session_key"], r["index"], r["fingerprint"], r["content"])
        for r in data.search_content(query, bot=bot, chat_type=chat_type, limit=10_000)
    ]


def _snapshot(data: MohobotData, statuses, abnormal=None, samples: list | None = None) -> dict:
    """Everything the panel reads from the loader, reduced to comparable values."""
    abnormal = _abnormal_map(statuses) if abnormal is None else abnormal
    mark = (lambda: None) if samples is None else (lambda: samples.append(_hot(data)))  # noqa: E731
    sessions = data.list_sessions(force=True)
    mark()
    out = {
        "sessions": [
            (s["session_key"], s["total"], s["last_ts"], s["display_name"],
             tuple(s.get("bots", ())))
            for s in sessions
        ],
        "counts": data.classification_counts(statuses, revision=3),
        "exempt": data.exempt_pending_counts(statuses),
        "pages": {}, "unreviewed": {}, "search": {},
    }
    mark()
    for session in sessions:
        sk = session["session_key"]
        first = data.page_entries(sk, statuses.get(sk, {}), abnormal.get(sk, {}), 1, 5)
        mark()
        out["pages"][sk] = (_page(data, sk, statuses, abnormal, 1),
                            _page(data, sk, statuses, abnormal, first["pages"]))
        out["unreviewed"][sk] = (
            tuple(data.unreviewed_fingerprints(sk, statuses.get(sk, {}))),
            data.unreviewed_count_session(sk, statuses.get(sk, {})),
            tuple(e["fingerprint"] for e in data.entries_by_fingerprints(
                sk, statuses.get(sk, {}), abnormal.get(sk, {}),
                data.unreviewed_fingerprints(sk, statuses.get(sk, {}))[:2],
            )),
        )
        mark()
    for query, bot, chat_type in QUERIES:
        out["search"][query, bot, chat_type] = _hits(data, query, bot, chat_type)
        mark()
    return out


def _row_iteration_counts(root: Path, statuses) -> dict[str, tuple[int, int, int]]:
    """The pre-#236 algorithm: classify every distinct row of every session."""
    data = MohobotData(root, exempt_uids=EXEMPT)
    out = {}
    for session in data.list_sessions(force=True):
        sk = session["session_key"]
        seen: set[str] = set()
        normal = abnormal = pending = 0
        for row in data.filtered_rows(sk):
            identity = _identity(sk, row)
            if identity in seen:
                continue
            seen.add(identity)
            state = statuses.get(sk, {}).get(identity)
            if state:
                status = state["status"]
            elif row["kind"] == "user" and row["uid"] in EXEMPT:
                status = "exempt"
            else:
                status = "unreviewed"
            if status == "normal":
                normal += 1
            elif status == "abnormal":
                abnormal += 1
            elif status == "unreviewed":
                pending += 1
        out[sk] = (normal, abnormal, pending)
    return out


def _summary_of(data: MohobotData, path: Path) -> tuple:
    idx = data._file_cache[str(path)]
    return (idx.session_total(True), idx.session_total(False), idx.distinct_total(), idx.last_ts,
            idx.display_name, tuple(idx.mid_ids), sorted(idx.mid_others), sorted(idx.nomid_fps),
            sorted(idx.nomid_keys.items()), dict(idx.exempt_counts),
            sorted(idx.search_text.split(chr(10))))  # prefilter only: order is irrelevant


def test_restart_restores_summaries_only_and_rows_load_on_demand(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    cache = tmp_path / "cache" / "loader_cache.db"
    first = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    expected = _snapshot(first, _judgements(root))
    assert _hot(first)[1] == 15 and _hot(first)[0] > 700  # the old behaviour: every row stays
    first.flush_cache()
    stored = cache_files(cache)
    assert len(stored) == 15
    assert all(entry["summary"]["row_count"] > 0 for entry in stored.values())

    # A restarted instance only reads metadata and summaries: no row is in memory.
    cold = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    statuses = _judgements(root)
    assert cold.classification_counts(statuses, revision=3) == expected["counts"]
    assert cold.exempt_pending_counts(statuses) == expected["exempt"]
    assert _hot(cold) == (0, 0)
    assert all(not idx.loaded for idx in cold._file_cache.values())
    for query, bot, chat_type in QUERIES:
        assert _hits(cold, query, bot, chat_type) == expected["search"][query, bot, chat_type]
    assert _hot(cold) == (0, 0)  # search reads rows without loading any index

    # Opening a session loads exactly that file, from the cache rather than history.
    with patch.object(cold, "_parse_line", side_effect=AssertionError("cache miss reparse")), \
            patch.object(cold, "_parse_merged_line", side_effect=AssertionError("cache miss reparse")):
        rows = cold.filtered_rows(PRIVATE)
        assert _hot(cold) == (54, 1)
        group = cold.filtered_rows(GROUP)
        assert _hot(cold) == (54 + 120, 2)
    assert len(rows) == 54 and rows[0]["mid"] == "p22-0" and rows[-1]["mid"] == ""
    assert len(group) == 80 and {row["bot"] for row in group} == {"bot_001", "bot_002"}
    assert [row["mid"] for row in group][-1] == ""
    assert _snapshot(cold, _judgements(root))["pages"][GROUP] == expected["pages"][GROUP]
    assert _snapshot(cold, statuses)["search"] == expected["search"]


def test_budgeted_instances_match_the_in_memory_instance(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    statuses = _judgements(root)
    abnormal = _abnormal_map(statuses)
    reference = MohobotData(root, exempt_uids=EXEMPT)
    reference._HOT_ROW_BUDGET, reference._HOT_FILE_BUDGET = 10 ** 9, 10 ** 9
    expected = _snapshot(reference, statuses, abnormal)
    assert _hot(reference)[1] == 15  # the reference really keeps everything in memory

    for number, cache in enumerate((None, tmp_path / "loader_cache.db")):
        data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
        data._HOT_ROW_BUDGET, data._HOT_FILE_BUDGET = 150, 2
        samples: list[tuple[int, int]] = []
        assert _snapshot(data, statuses, abnormal, samples) == expected
        # No single file exceeds the row budget, so the budget is a hard bound
        # after every entry point, with or without a cache to fall back to.
        assert max(rows for rows, _files in samples) <= 150, (number, samples)
        assert max(files for _rows, files in samples) <= 2, (number, samples)
        assert any(rows == 120 for rows, _files in samples)  # the largest file did get loaded
        if cache is not None:
            data.close()


def test_summary_counts_equal_row_iteration(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    statuses = _judgements(root)
    assert any(state["status"] == "skipped" for states in statuses.values() for state in states.values())
    expected = _row_iteration_counts(root, statuses)
    assert sum(counts[0] for counts in expected.values()) > 0
    assert sum(counts[1] for counts in expected.values()) > 0
    assert sum(counts[2] for counts in expected.values()) > 0

    for cache in (None, tmp_path / "loader_cache.db"):
        for budget in (10 ** 9, 40):
            data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
            data._HOT_ROW_BUDGET = budget
            assert data.classification_counts(statuses, revision=5) == expected
            assert data.unreviewed_counts(statuses, revision=5) == {
                sk: counts[2] for sk, counts in expected.items() if counts[2]
            }
            if cache is None:
                continue
            data.flush_cache()
            # Restored summaries classify identically without loading a single row.
            cold = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
            assert cold.classification_counts(statuses, revision=5) == expected
            assert _hot(cold) == (0, 0)
            counted = cold.exempt_pending_counts(statuses)
            assert _hot(cold) == (0, 0)
            exempt_open = 0
            for session in cold.list_sessions(force=True):
                sk = session["session_key"]
                for row in cold.filtered_rows(sk):  # exempt rows still without a verdict
                    if (row["kind"] == "user" and row["uid"] in EXEMPT
                            and _identity(sk, row) not in statuses.get(sk, {})):
                        exempt_open += 1
            assert sum(counted.values()) == exempt_open > 0
            cold.close()


def test_incremental_summary_matches_a_fresh_full_parse(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    group = root / "history" / "group" / "1000000.jsonl"
    private = root / "history" / "bot_001" / "private" / "2000000.jsonl"
    data = MohobotData(root, exempt_uids=EXEMPT)
    data.list_sessions(force=True)
    before = _summary_of(data, group)
    with patch.object(data, "_summary_rebuild", wraps=data._summary_rebuild) as rebuild:
        # Pure append: an exempt admin message, a bot reply and a message without id.
        _append(private, [
            _user("late-p", ADMIN, "needle-alpha 追加", BASE + 5_000),
            _sent("late-pb", "bot_001", "bot 追加", BASE + 5_001),
            _user("", "3000000", "no-mid-message 追加", BASE + 5_002),
        ])
        data.list_sessions(force=True)
        # A reference to a Bot message that is archived later: pending until then.
        _append(group, [_user("g0-wait", "4000001", "等迟到", BASE + 5_010, group="1000000",
                              message=[{"type": "reply", "data": {"id": "g0-late"}}] + _text("等迟到"))])
        data.list_sessions(force=True)
        assert _summary_of(data, group) == before  # pending rows are not published
        _append(group, [_sent("g0-late", "bot_002", "迟到的 bot", BASE + 5_011, group="1000000")])
        data.list_sessions(force=True)
        assert rebuild.call_count == 0  # appends and the late owner never rescan published rows

    fresh = MohobotData(root, exempt_uids=EXEMPT)
    fresh.list_sessions(force=True)
    for target in (group, private):
        assert _summary_of(data, target) == _summary_of(fresh, target)
    index = data._file_cache[str(private)]
    assert index.display_name == "成员3000000" and index.session_total(False) == 45
    published = data.filtered_rows("_merged/group/1000000")
    assert published[-2]["mid"] == "g0-wait" and published[-2]["bot"] == "bot_002"

    # A same-length rewrite invalidates the file: the summary is rebuilt from scratch.
    old, new = '"needle-alpha 私聊消息 1"'.encode(), '"needle-alpha 私聊消息 9"'.encode()
    raw = private.read_bytes()
    assert raw.count(old) == 1 and len(old) == len(new)
    private.write_bytes(raw.replace(old, new))
    with patch.object(data, "_summary_rebuild", wraps=data._summary_rebuild) as rebuild:
        data.list_sessions(force=True)
    assert rebuild.call_count == 1
    fresh = MohobotData(root, exempt_uids=EXEMPT)
    fresh.list_sessions(force=True)
    assert _summary_of(data, private) == _summary_of(fresh, private)
    rewritten = next(r for r in data.filtered_rows("bot_001/private/2000000")
                     if r["mid"] == "p10-1")
    assert rewritten["text"] == "needle-alpha 私聊消息 9"
    hit = [r for r in data.search_content("私聊消息 9", bot="bot_001", chat_type="private")
           if r["message_id"] == "p10-1"]
    assert len(hit) == 1 and hit[0]["index"] == 2  # p10-1 follows user p10-0 and bot pb10-0


def test_dirty_rows_are_persisted_before_eviction(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    data._HOT_ROW_BUDGET, data._HOT_FILE_BUDGET = 150, 2
    data.list_sessions(force=True)  # parses everything; eviction flushes what it removes
    assert _hot(data) == (120, 1)  # 96 + 120 rows exceed the budget: the older group was evicted
    assert len(data._dirty) <= 1  # only the file still in memory awaits the periodic save
    rel = "history/group/1000000.jsonl"  # evicted while parsing the later groups
    stored = cache_entry(cache, rel)
    assert stored["summary"]["row_count"] == 60 and len(stored["pending_rows"]) == 12
    data.close()
    assert data._dirty == set()

    cold = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    for session in cold.list_sessions(force=True):
        sk = session["session_key"]
        assert cold.filtered_rows(sk) == data.filtered_rows(sk)
        assert cold.load_entries(sk) == data.load_entries(sk)
    assert cold._dirty == set()
    cold.close()


def test_close_flushes_once_then_serves_from_memory(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _build(root)
    cache = tmp_path / "loader_cache.db"
    rel = "history/bot_003/private/2000003.jsonl"
    data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    data.list_sessions(force=True)
    data.close()
    before = cache_entry(cache, rel)
    _append(root / rel, [_user("after-close", "3000003", "关闭之后", BASE + 6_000)])
    sessions = {s["session_key"]: s["total"] for s in data.list_sessions(force=True)}
    assert sessions["bot_003/private/2000003"] == before["summary"]["row_count"] + 1
    assert data.filtered_rows("bot_003/private/2000003")[-1]["mid"] == "after-close"
    assert data._dirty == set() and data._store is None
    assert cache_entry(cache, rel) == before


def test_entry_point_drops_the_legacy_json_sidecar(tmp_path: Path) -> None:
    legacy = tmp_path / "review" / "data" / "loader_cache.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"version": 13, "files": {}}', encoding="utf-8")
    _drop_legacy_sidecar(legacy)
    assert not legacy.exists()
    _drop_legacy_sidecar(legacy)  # already gone: nothing to do
    _drop_legacy_sidecar(tmp_path / "missing" / "loader_cache.json")


def test_duplicate_exempt_nomid_private_rows_preserve_pending_count(tmp_path: Path) -> None:
    """Repeated no-mid admin rows share one identity in distinct_total()."""
    root = tmp_path / "data"
    rel = "history/bot_001/private/2000001.jsonl"
    sk = "bot_001/private/2000001"
    admin_msg = _user("", ADMIN, "hello alpha", BASE + 1)
    _append(root / rel, [
        admin_msg, dict(admin_msg), _user("m1", "3000001", "needle", BASE + 2),
    ])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    try:
        data.list_sessions(force=True)
        assert data.classification_counts({})[sk] == (0, 0, 1)
        assert data.unreviewed_counts({}) == {sk: 1}
        data.flush_cache()
        _append(root / rel, [
            dict(admin_msg), _user("m2", "3000002", "second", BASE + 3),
        ])
        data.list_sessions(force=True)
        assert data.classification_counts({})[sk] == (0, 0, 2)
        assert data.unreviewed_counts({}) == {sk: 2}
        data.flush_cache()
    finally:
        data.close()
    cold = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    try:
        assert cold.classification_counts({})[sk] == (0, 0, 2)
        assert cold.unreviewed_counts({}) == {sk: 2}
        assert len(cold.filtered_rows(sk)) == 5
    finally:
        cold.close()


def test_corrupt_cache_content_is_rebuilt(tmp_path: Path) -> None:
    """Internal cache corruption must be discarded and rebuilt, not crash/hide rows."""
    sk = "bot_001/private/2000001"
    rel = "history/bot_001/private/2000001.jsonl"
    events = [
        _user("m1", "3000001", "hello alpha", BASE + 1),
        _sent("b1", "bot_001", "reply beta", BASE + 2),
    ]
    corruptions = {
        "summary_bad_json": "UPDATE files SET summary = '{broken'",
        "summary_array": "UPDATE files SET summary = '[]'",
        "summary_wrong_type": "UPDATE files SET summary = '[1]'",
        "bots_bad_json": "UPDATE files SET bots = '{bad'",
        "missing_rows": "DELETE FROM cache_rows",
        "bad_row_time": "UPDATE cache_rows SET time = 'bad'",
        "drop_summary_column": "ALTER TABLE files DROP COLUMN summary",
    }
    for mode, sql in corruptions.items():
        root = tmp_path / mode / "data"
        _append(root / rel, events)
        cache = tmp_path / mode / "loader_cache.db"
        data = MohobotData(root, cache_path=cache)
        try:
            assert data.list_sessions(force=True)[0]["total"] == 2
            assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1", "b1"]
            data.flush_cache()
        finally:
            data.close()
        with closing(sqlite3.connect(str(cache))) as conn, conn:
            conn.execute(sql)
        restarted = MohobotData(root, cache_path=cache)
        try:
            sessions = restarted.list_sessions(force=True)
            assert [(s["session_key"], s["total"]) for s in sessions] == [(sk, 2)], mode
            hits = restarted.search_content("alpha", limit=10)
            assert [h["message_id"] for h in hits] == ["m1"], mode
            assert [row["mid"] for row in restarted.filtered_rows(sk)] == ["m1", "b1"], mode
            restarted.flush_cache()
            assert cache_version(cache) == SCHEMA_VERSION, mode
        finally:
            restarted.close()
        cold = MohobotData(root, cache_path=cache)
        try:
            assert [(s["session_key"], s["total"]) for s in cold.list_sessions(force=True)] == [(sk, 2)], mode
            assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "b1"], mode
            assert cache_entry(cache, rel) is not None, mode
        finally:
            cold.close()


def test_single_file_over_row_budget_is_released_after_use(tmp_path: Path) -> None:
    """A file larger than the whole hot budget must not stay resident."""
    root = tmp_path / "data"
    hist = root / "history" / "bot_001" / "private" / "2000101.jsonl"
    sk = "bot_001/private/2000101"
    _append(hist, [
        _user("m1", "3000001", "first needle-alpha", BASE + 1),
        _user("m2", "3000001", "second", BASE + 2),
        _user("m3", "3000001", "third", BASE + 3),
    ])
    cache = tmp_path / "loader_cache.db"
    for cache_path in (None, cache):
        data = MohobotData(root, cache_path=cache_path)
        data._HOT_ROW_BUDGET = 1
        data._HOT_FILE_BUDGET = 1
        try:
            assert data.list_sessions(force=True)[0]["total"] == 3
            assert _hot(data) == (0, 0)
            assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1", "m2", "m3"]
            assert _hot(data) == (0, 0)
            assert data._file_cache[str(hist)].search_text == ""  # no full text resident
            hits = data.search_content("needle-alpha")
            assert [hit["message_id"] for hit in hits] == ["m1"]
            assert _hot(data) == (0, 0)
        finally:
            data.close()
    cold = MohobotData(root, cache_path=cache)
    cold._HOT_ROW_BUDGET = 1
    cold._HOT_FILE_BUDGET = 1
    try:
        assert cold.list_sessions(force=True)[0]["total"] == 3
        assert [hit["message_id"] for hit in cold.search_content("needle-alpha")] == ["m1"]
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2", "m3"]
        assert _hot(cold) == (0, 0)
        assert cold._file_cache[str(hist)].search_text == ""
    finally:
        cold.close()


def test_search_text_resident_summary_is_bounded(tmp_path: Path) -> None:
    """Full searchable text lives in SQLite, not in each resident _FileIndex."""
    root = tmp_path / "data"
    _build(root)
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    try:
        assert data.search_content("needle-alpha", limit=100)
        assert all(idx.search_text == "" for idx in data._file_cache.values())
        stored = cache_files(cache)
        assert stored and all("search_text" not in entry for entry in stored.values())
    finally:
        data.close()


def test_cache_row_semantic_tamper_is_invalidated_on_search(tmp_path: Path) -> None:
    """Valid-SQLite but semantically wrong cached rows must rebuild from history."""
    root = tmp_path / "data"
    sk = "bot_001/private/2000103"
    rel = "history/bot_001/private/2000103.jsonl"
    _append(root / rel, [
        _user("m1", "3000001", "needle alpha", BASE + 1),
        _sent("b1", "bot_001", "reply beta", BASE + 2),
    ])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    try:
        assert data.search_content("alpha")
        data.flush_cache()
    finally:
        data.close()
    with closing(sqlite3.connect(str(cache))) as conn, conn:
        conn.execute("UPDATE cache_rows SET text = 'needle gamma' WHERE text = 'needle alpha'")
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [hit["message_id"] for hit in cold.search_content("alpha")] == ["m1"]
        assert cold.search_content("gamma") == []
        assert [row["text"] for row in cold.filtered_rows(sk)] == ["needle alpha", "reply beta"]
    finally:
        cold.close()
    # Summary semantic fields are covered by the same integrity check.
    with closing(sqlite3.connect(str(cache))) as conn, conn:
        row = conn.execute(
            "SELECT summary FROM files WHERE path = ?", (rel,)
        ).fetchone()
        summary = json.loads(row[0])
        summary["display_name"] = "WRONG"
        conn.execute(
            "UPDATE files SET summary = ?, search_text = 'nothing' WHERE path = ?",
            (json.dumps(summary), rel),
        )
    restarted = MohobotData(root, cache_path=cache)
    try:
        sessions = restarted.list_sessions(force=True)
        assert sessions and sessions[0]["display_name"] != "WRONG"
        assert [hit["message_id"] for hit in restarted.search_content("alpha")] == ["m1"]
    finally:
        restarted.close()


def test_exempt_summary_is_rebuilt_when_admin_list_changes(tmp_path: Path) -> None:
    root = tmp_path / "data"
    sk = "bot_001/private/2000102"
    hist = root / "history" / "bot_001" / "private" / "2000102.jsonl"
    admin = _user("", ADMIN, "admin no mid", BASE + 1)
    _append(hist, [admin, dict(admin), _user("m1", "3000001", "ordinary", BASE + 2)])
    cache = tmp_path / "loader_cache.db"
    first = MohobotData(root, cache_path=cache, exempt_uids=EXEMPT)
    try:
        assert first.classification_counts({})[sk] == (0, 0, 1)
        assert first.exempt_pending_counts({}) == {sk: 1}  # unique identity, not 2 rows
        first.flush_cache()
    finally:
        first.close()
    # Restart after admins are cleared: the old exempt summary must not be used.
    changed = MohobotData(root, cache_path=cache, exempt_uids=set())
    try:
        assert changed.classification_counts({})[sk] == (0, 0, 2)
        assert changed.unreviewed_counts({}) == {sk: 2}
        assert changed.exempt_pending_counts({}) == {}
        assert changed.list_sessions(force=True)[0]["total"] == 3
    finally:
        changed.close()


def test_stale_background_cache_save_cannot_overwrite_newer_revision(tmp_path: Path) -> None:
    """Old background snapshot must not overwrite a newer eviction save (N4)."""
    import threading
    import time

    from review.cache_store import LoaderCacheStore

    root = tmp_path / "data"
    sk = "bot_001/private/2000104"
    hist = root / "history" / "bot_001" / "private" / "2000104.jsonl"
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    seed = MohobotData(root, cache_path=cache)
    try:
        seed.filtered_rows(sk)
        seed.flush_cache()
    finally:
        seed.close()

    data = MohobotData(root, cache_path=cache)
    data._HOT_ROW_BUDGET = 100
    data._HOT_FILE_BUDGET = 10
    data._last_save = time.time() + 1000
    entered, release = threading.Event(), threading.Event()
    orig_write = LoaderCacheStore.write_entries
    state = {"first": True}

    def slow_write(self, entries):
        if state["first"]:
            state["first"] = False
            entered.set()
            assert release.wait(10)
        return orig_write(self, entries)

    try:
        _append(hist, [_user("m2", "3000001", "second", BASE + 2)])
        assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1", "m2"]
        with patch.object(LoaderCacheStore, "write_entries", slow_write):
            thread = threading.Thread(target=lambda: data._save_cache(force=True))
            thread.start()
            assert entered.wait(5)
            _append(hist, [_user("m3", "3000001", "third", BASE + 3)])
            data._HOT_ROW_BUDGET = 1
            data.list_sessions(force=True)  # parses m3, evicts oversized index synchronously
            release.set()
            thread.join(10)
            assert not thread.is_alive()
    finally:
        release.set()
        data.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2", "m3"]
        assert [hit["message_id"] for hit in cold.search_content("third")] == ["m3"]
    finally:
        cold.close()


def test_stale_background_save_cannot_resurrect_deleted_file(tmp_path: Path) -> None:
    import threading
    import time

    from review.cache_store import LoaderCacheStore

    root = tmp_path / "data"
    sk = "bot_001/private/2000105"
    hist = root / "history" / "bot_001" / "private" / "2000105.jsonl"
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    seed = MohobotData(root, cache_path=cache)
    try:
        seed.filtered_rows(sk)
        seed.flush_cache()
    finally:
        seed.close()

    data = MohobotData(root, cache_path=cache)
    data._HOT_ROW_BUDGET = 100
    data._HOT_FILE_BUDGET = 10
    data._last_save = time.time() + 1000
    entered, release = threading.Event(), threading.Event()
    orig_write = LoaderCacheStore.write_entries
    state = {"first": True}

    def slow_write(self, entries):
        if state["first"]:
            state["first"] = False
            entered.set()
            assert release.wait(10)
        return orig_write(self, entries)

    try:
        _append(hist, [_user("m2", "3000001", "second", BASE + 2)])
        data.filtered_rows(sk)
        with patch.object(LoaderCacheStore, "write_entries", slow_write):
            thread = threading.Thread(target=lambda: data._save_cache(force=True))
            thread.start()
            assert entered.wait(5)
            hist.unlink()
            assert data.list_sessions(force=True) == []
            release.set()
            thread.join(10)
            assert not thread.is_alive()
    finally:
        release.set()
        data.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert cold.list_sessions(force=True) == []
        assert cache_files(cache) == {}
    finally:
        cold.close()
    _append(hist, [_user("m3", "3000001", "recreated", BASE + 3)])
    again = MohobotData(root, cache_path=cache)
    try:
        assert again.list_sessions(force=True)[0]["total"] == 1
        assert [hit["message_id"] for hit in again.search_content("recreated")] == ["m3"]
    finally:
        again.close()


def test_two_writers_cas_reject_stale_snapshot(tmp_path: Path) -> None:
    """N8: 两个独立 loader 共享缓存库时, 旧基线快照不能覆盖新写入。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000110"
    hist = root / "history" / "bot_001" / "private" / "2000110.jsonl"
    _append(hist, [_user("m1", "3000001", "stale-query", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    seed = MohobotData(root, cache_path=cache)
    try:
        seed.filtered_rows(sk)
        seed.flush_cache()
    finally:
        seed.close()
    a = MohobotData(root, cache_path=cache)
    b = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1"]
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1"]
        stale_entry = b._entry_for_cache(b._file_cache[str(hist)], str(hist))
        _append(hist, [_user("m2", "3000001", "fresh-query", BASE + 2)])
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1", "m2"]
        a.flush_cache()
        # B 不知道 A 已提交新 revision, 仍写入自己的旧基线快照。
        from review.cache_store import LoaderCacheStore

        store = LoaderCacheStore(cache)
        try:
            store.open()
            store.write_entries([stale_entry])
        finally:
            store.close()
        assert [hit["message_id"] for hit in a.search_content("fresh-query")] == ["m2"]
    finally:
        a.close()
        b.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2"]
        assert [hit["message_id"] for hit in cold.search_content("fresh-query")] == ["m2"]
        assert [hit["message_id"] for hit in cold.search_content("stale-query")] == ["m1"]
    finally:
        cold.close()


def test_two_writers_no_seed_cas_reject_stale_insert(tmp_path: Path) -> None:
    root = tmp_path / "data"
    sk = "bot_001/private/2000113"
    hist = root / "history" / "bot_001" / "private" / "2000113.jsonl"
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    a = MohobotData(root, cache_path=cache)
    b = MohobotData(root, cache_path=cache)
    try:
        a.filtered_rows(sk)
        b.filtered_rows(sk)
        stale_entry = b._entry_for_cache(b._file_cache[str(hist)], str(hist))
        _append(hist, [_user("m2", "3000001", "fresh-query", BASE + 2)])
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1", "m2"]
        a.flush_cache()
        from review.cache_store import LoaderCacheStore

        store = LoaderCacheStore(cache)
        try:
            store.open()
            store.write_entries([stale_entry])
        finally:
            store.close()
        assert [hit["message_id"] for hit in a.search_content("fresh-query")] == ["m2"]
    finally:
        a.close()
        b.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2"]
        assert [hit["message_id"] for hit in cold.search_content("fresh-query")] == ["m2"]
    finally:
        cold.close()


def test_delete_before_first_cache_write_blocks_stale_insert(tmp_path: Path) -> None:
    """N9: 数据库尚无该 path 时删除仍写墓碑, 旧快照不能随后插入孤儿条目。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000111"
    hist = root / "history" / "bot_001" / "private" / "2000111.jsonl"
    _append(hist, [_user("m1", "3000001", "old", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    try:
        data.filtered_rows(sk)
        stale_entry = data._entry_for_cache(data._file_cache[str(hist)], str(hist))
        hist.unlink()
        assert data.list_sessions(force=True) == []
        from review.cache_store import LoaderCacheStore

        store = LoaderCacheStore(cache)
        try:
            store.open()
            store.write_entries([stale_entry])
            assert list(store.load_tombstones()) == [
                "history/bot_001/private/2000111.jsonl"
            ]
        finally:
            store.close()
    finally:
        data.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert cold.list_sessions(force=True) == []
        assert cache_files(cache) == {}
    finally:
        cold.close()
    _append(hist, [_user("m2", "3000001", "recreated", BASE + 2)])
    again = MohobotData(root, cache_path=cache)
    try:
        assert again.list_sessions(force=True)[0]["total"] == 1
        assert [hit["message_id"] for hit in again.search_content("recreated")] == ["m2"]
    finally:
        again.close()


def test_evicted_cold_summary_keeps_no_identity_collections(tmp_path: Path) -> None:
    """N10: 行淘汰/冷恢复后身份集合不常驻, 标量总数与分类仍正确。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000112"
    hist = root / "history" / "bot_001" / "private" / "2000112.jsonl"
    events = [
        _user(str(100000 + i), "3000001", f"msg-{i}", BASE + i)
        for i in range(1200)
    ]
    events.extend(
        _user(f"nonnum-{i}", "3000001", f"text-{i}", BASE + 1200 + i)
        for i in range(300)
    )
    events.extend(
        _user("", "3000001", f"nomid-{i}", BASE + 1500 + i)
        for i in range(200)
    )
    events.append(_user("", ADMIN, "admin-nomid", BASE + 1800))
    _append(hist, events)
    total = len(events)
    cache = tmp_path / "loader_cache.db"
    for cache_path in (None, cache):
        for phase in ("first", "cold"):
            if phase == "cold" and cache_path is None:
                continue
            if phase == "first" and cache_path is cache:
                data = MohobotData(root, cache_path=cache_path, exempt_uids=EXEMPT)
            elif phase == "cold":
                data = MohobotData(root, cache_path=cache_path, exempt_uids=EXEMPT)
            else:
                data = MohobotData(root, cache_path=None, exempt_uids=EXEMPT)
            data._HOT_ROW_BUDGET = 1
            data._HOT_FILE_BUDGET = 1
            try:
                assert data.list_sessions(force=True)[0]["total"] == total
                idx = data._file_cache[str(hist)]
                assert idx.loaded is False
                assert len(idx.mid_ids) == 0
                assert len(idx.mid_others) == 0
                assert len(idx.nomid_fps) == 0
                assert len(idx.nomid_keys) == 0
                assert len(idx.exempt_counts) == 0
                assert idx.distinct_total() == total
                assert _hot(data) == (0, 0)
                assert data.classification_counts({})[sk] == (0, 0, total - 1)
                assert data.exempt_pending_counts({}) == {sk: 1}
                assert _hot(data) == (0, 0)
                assert idx.loaded is False and idx.mid_ids.tobytes() == b""
            finally:
                data.close()
    entries = cache_files(cache)
    summary = entries["history/bot_001/private/2000112.jsonl"]["summary"]
    assert summary["nomid_count"] == 201
    assert summary["rows_with_mid"] == 1500


def test_cas_conflict_refreshes_and_flushes_latest_snapshot(tmp_path: Path) -> None:
    """N11: CAS 拒绝不能静默丢 dirty; 旧 writer 按最新 history 刷新基线后可落盘。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000114"
    rel = "history/bot_001/private/2000114.jsonl"
    hist = root / rel
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    seed = MohobotData(root, cache_path=cache)
    try:
        seed.filtered_rows(sk)
        seed.flush_cache()
    finally:
        seed.close()
    a = MohobotData(root, cache_path=cache)
    b = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1"]
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1"]
        _append(hist, [_user("m2", "3000001", "second", BASE + 2)])
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1", "m2"]
        a.flush_cache()
        with closing(sqlite3.connect(str(cache))) as conn:
            rev_a, size_a = conn.execute(
                "SELECT revision, size FROM files WHERE path = ?", (rel,)
            ).fetchone()
        assert size_a == hist.stat().st_size
        assert b._file_cache[str(hist)].cache_base_revision < rev_a
        _append(hist, [_user("m3", "3000001", "third", BASE + 3)])
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1", "m2", "m3"]
        b.flush_cache()
        assert b._dirty == set()
        with closing(sqlite3.connect(str(cache))) as conn:
            rev_b, size_b = conn.execute(
                "SELECT revision, size FROM files WHERE path = ?", (rel,)
            ).fetchone()
        assert rev_b > rev_a
        assert size_b == hist.stat().st_size
        cached = cache_entry(cache, rel)
        assert [row[1] for row in cached["rows"]] == ["m1", "m2", "m3"]
        _append(hist, [_user("m4", "3000001", "fourth", BASE + 4)])
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1", "m2", "m3", "m4"]
        b.flush_cache()
        with closing(sqlite3.connect(str(cache))) as conn:
            assert conn.execute(
                "SELECT size FROM files WHERE path = ?", (rel,)
            ).fetchone()[0] == hist.stat().st_size
    finally:
        a.close()
        b.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2", "m3", "m4"]
        assert [hit["message_id"] for hit in cold.search_content("fourth")] == ["m4"]
    finally:
        cold.close()


def test_stale_writer_flush_refreshes_instead_of_overwriting_fresh(tmp_path: Path) -> None:
    """CAS 冲突重试必须写回当前 history; 不能把旧 writer 的陈旧行覆盖新快照。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000115"
    rel = "history/bot_001/private/2000115.jsonl"
    hist = root / rel
    _append(hist, [_user("m1", "3000001", "stale-query", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    a = MohobotData(root, cache_path=cache)
    b = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1"]
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1"]
        _append(hist, [_user("m2", "3000001", "fresh-query", BASE + 2)])
        assert [row["mid"] for row in a.filtered_rows(sk)] == ["m1", "m2"]
        a.flush_cache()
        # B 仍持有陈旧快照, flush 冲突后应先按当前 history 刷新再写。
        b.flush_cache()
        assert b._dirty == set()
        assert [row["mid"] for row in b.filtered_rows(sk)] == ["m1", "m2"]
        assert [hit["message_id"] for hit in a.search_content("fresh-query")] == ["m2"]
    finally:
        a.close()
        b.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "m2"]
        assert [hit["message_id"] for hit in cold.search_content("fresh-query")] == ["m2"]
        assert [hit["message_id"] for hit in cold.search_content("stale-query")] == ["m1"]
    finally:
        cold.close()


def test_save_in_flight_uses_memory_and_invalidates_classification_cache(tmp_path: Path) -> None:
    """N13: 缓存写入阻塞期间读/搜索用内存最新行, 提交后同 revision 分类不命中旧缓存。"""
    import threading
    import time

    from review.cache_store import LoaderCacheStore

    root = tmp_path / "data"
    sk = "bot_001/private/2000120"
    rel = "history/bot_001/private/2000120.jsonl"
    hist = root / rel
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    seed = MohobotData(root, cache_path=cache)
    try:
        seed.filtered_rows(sk)
        seed.flush_cache()
    finally:
        seed.close()
    data = MohobotData(root, cache_path=cache)
    data._last_save = time.time() + 1000
    entered, release = threading.Event(), threading.Event()
    orig_write = LoaderCacheStore.write_entries
    state = {"first": True}

    def slow_write(self, entries):
        if state["first"]:
            state["first"] = False
            entered.set()
            assert release.wait(10)
        return orig_write(self, entries)

    try:
        assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1"]
        _append(hist, [_user("m2", "3000001", "second", BASE + 2)])
        assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1", "m2"]
        data._last_save = time.time() + 1000
        with patch.object(LoaderCacheStore, "write_entries", slow_write):
            thread = threading.Thread(target=lambda: data.flush_cache())
            thread.start()
            assert entered.wait(5)
            statuses = {sk: {"mid:m1": {"status": "normal"}}}
            assert data.classification_counts(statuses, revision=7)[sk] == (1, 0, 1)
            assert [hit["message_id"] for hit in data.search_content("second")] == ["m2"]
            release.set()
            thread.join(10)
            assert not thread.is_alive()
        assert data._dirty == set()
        assert data.classification_counts(statuses, revision=7)[sk] == (1, 0, 1)
        assert [hit["message_id"] for hit in data.search_content("second")] == ["m2"]
    finally:
        release.set()
        data.close()
    cold = MohobotData(root, cache_path=cache)
    try:
        assert [hit["message_id"] for hit in cold.search_content("second")] == ["m2"]
        assert cold.classification_counts({sk: {"mid:m1": {"status": "normal"}}}, revision=7)[sk] == (1, 0, 1)
    finally:
        cold.close()


def test_multi_statement_cache_reads_use_one_snapshot(tmp_path: Path) -> None:
    """N14: 另一 writer 在读取元数据与行之间提交, 不应误判缓存损坏。"""
    import threading
    import time

    from review.cache_store import LoaderCacheStore

    for mode in ("rows", "entry"):
        root = tmp_path / mode / "data"
        sk = "bot_001/private/2000121"
        rel = "history/bot_001/private/2000121.jsonl"
        hist = root / rel
        _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
        cache = tmp_path / mode / "loader_cache.db"
        seed = MohobotData(root, cache_path=cache)
        try:
            seed.filtered_rows(sk)
            seed.flush_cache()
        finally:
            seed.close()
        _append(hist, [_user("m2", "3000001", "second", BASE + 2)])
        writer_data = MohobotData(root, cache_path=cache)
        writer_data._last_save = time.time() + 1000
        assert [row["mid"] for row in writer_data.filtered_rows(sk)] == ["m1", "m2"]
        reader = LoaderCacheStore(cache)
        reader.open()
        entered, release = threading.Event(), threading.Event()
        orig_decode = LoaderCacheStore._decode
        state = {"first": True}

        def slow_decode(row):
            entry = orig_decode(row)
            if entry.get("path") == rel and state["first"]:
                state["first"] = False
                entered.set()
                assert release.wait(10)
            return entry

        result: dict = {}

        def run_reader():
            try:
                result["value"] = (
                    reader.load_rows(rel) if mode == "rows" else reader.load_entry(rel)
                )
            except Exception as exc:  # 记录给主线程断言
                result["error"] = exc

        try:
            with patch.object(LoaderCacheStore, "_decode", staticmethod(slow_decode)):
                thread = threading.Thread(target=run_reader)
                thread.start()
                assert entered.wait(5)
                writer_data.flush_cache()
                release.set()
                thread.join(10)
                assert not thread.is_alive()
            assert "error" not in result, result.get("error")
            if mode == "rows":
                assert [row[1] for row in result["value"]] == ["m1"]
            else:
                assert [row[1] for row in result["value"]["rows"]] == ["m1"]
        finally:
            release.set()
            reader.close()
            writer_data.close()


def test_concurrent_first_initialization_records_dirty_files(tmp_path: Path) -> None:
    """N15: 并发首次请求阻塞在 open 时, 初始化完成后解析结果必须可落盘。"""
    import threading

    from review.cache_store import LoaderCacheStore

    class TrackingLock:
        def __init__(self):
            self._lock = threading.Lock()
            self.contended = threading.Event()

        def __enter__(self):
            if not self._lock.acquire(blocking=False):
                self.contended.set()
                self._lock.acquire()
            return self

        def __exit__(self, *exc):
            self._lock.release()
            return False

    root = tmp_path / "data"
    rel = "history/bot_001/private/2000122.jsonl"
    _append(root / rel, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    tracking = TrackingLock()
    data._init_lock = tracking
    entered, release = threading.Event(), threading.Event()
    orig_open = LoaderCacheStore.open
    state = {"first": True}

    def slow_open(self):
        if state["first"]:
            state["first"] = False
            entered.set()
            assert release.wait(10)
        return orig_open(self)

    errors: list[BaseException] = []

    def run():
        try:
            data.list_sessions(force=True)
        except BaseException as exc:
            errors.append(exc)

    try:
        with patch.object(LoaderCacheStore, "open", slow_open):
            first = threading.Thread(target=run)
            first.start()
            assert entered.wait(5)
            second = threading.Thread(target=run)
            second.start()
            assert tracking.contended.wait(5)
            release.set()
            first.join(10)
            second.join(10)
            assert not first.is_alive() and not second.is_alive()
        assert not errors, errors
        data.flush_cache()
        files = cache_files(cache)
        assert rel in files
        entry = cache_entry(cache, rel)
        assert [row[1] for row in entry["rows"]] == ["m1"]
    finally:
        release.set()
        data.close()


def test_invalid_tombstone_revision_recovers_cold(tmp_path: Path) -> None:
    """N16: 非整数 tombstone revision 不能抛裸 ValueError, 应作废缓存冷恢复。"""
    root = tmp_path / "data"
    sk = "bot_001/private/2000123"
    rel = "history/bot_001/private/2000123.jsonl"
    hist = root / rel
    _append(hist, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    try:
        data.filtered_rows(sk)
        hist.unlink()
        assert data.list_sessions(force=True) == []
    finally:
        data.close()
    with closing(sqlite3.connect(str(cache))) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM files WHERE deleted = 1").fetchone()[0] == 1
        conn.execute("UPDATE files SET revision = 'not-an-int' WHERE deleted = 1")
    cold = MohobotData(root, cache_path=cache)
    try:
        assert cold.list_sessions(force=True) == []
        _append(hist, [_user("m2", "3000001", "recreated", BASE + 2)])
        assert cold.list_sessions(force=True)[0]["total"] == 1
        assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m2"]
    finally:
        cold.close()
    restarted = MohobotData(root, cache_path=cache)
    try:
        assert [row["mid"] for row in restarted.filtered_rows(sk)] == ["m2"]
    finally:
        restarted.close()


def test_missing_identity_index_row_is_detected_and_rebuilt(tmp_path: Path) -> None:
    """N18: 身份索引缺行/篡改被校验发现, 分类计数与明细保持一致。"""
    for mode, sql in {
        "deleted": "DELETE FROM identities WHERE identity = 'mid:m1'",
        "tampered": "UPDATE identities SET identity = 'mid:wrong' WHERE identity = 'mid:m1'",
    }.items():
        root = tmp_path / mode / "data"
        sk = "bot_001/private/2000124"
        rel = "history/bot_001/private/2000124.jsonl"
        _append(root / rel, [
            _user("m1", "3000001", "first", BASE + 1),
            _sent("b1", "bot_001", "reply", BASE + 2),
        ])
        cache = tmp_path / mode / "loader_cache.db"
        data = MohobotData(root, cache_path=cache)
        try:
            assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1", "b1"]
            data.flush_cache()
        finally:
            data.close()
        with closing(sqlite3.connect(str(cache))) as conn, conn:
            conn.execute(sql)
        statuses = {sk: {"mid:m1": {"status": "normal"}}}
        cold = MohobotData(root, cache_path=cache)
        try:
            assert cold.classification_counts(statuses, revision=5)[sk] == (1, 0, 1), mode
            assert [row["mid"] for row in cold.filtered_rows(sk)] == ["m1", "b1"], mode
            page = cold.page_entries(sk, statuses[sk], {}, 1, 10)
            assert [(row["message_id"], row["status"]) for row in page["entries"]] == [
                ("m1", "normal"), ("b1", "unreviewed"),
            ], mode
        finally:
            cold.close()


def test_load_tombstones_failure_recovers_cold_without_unbound_error(tmp_path: Path) -> None:
    """N19: 连续墓碑读取失败进入冷恢复, 不抛 UnboundLocalError。"""
    from review.cache_store import CacheStoreError, LoaderCacheStore

    root = tmp_path / "data"
    sk = "bot_001/private/2000125"
    rel = "history/bot_001/private/2000125.jsonl"
    _append(root / rel, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    try:
        with patch.object(
            LoaderCacheStore, "load_tombstones", side_effect=CacheStoreError("injected"),
        ):
            assert data.list_sessions(force=True)[0]["total"] == 1
            assert [row["mid"] for row in data.filtered_rows(sk)] == ["m1"]
    finally:
        data.close()


def test_large_identity_validation_streams_without_full_python_copy(tmp_path: Path) -> None:
    """N20: 大身份表校验按行的常量内存流式摘要, 不构造完整 Python 副本。"""
    import tracemalloc
    from review.cache_store import (
        LoaderCacheStore, _FILE_COLUMNS, _normalize_digest_value,
    )

    root = tmp_path / "data"
    sk = "bot_001/private/2000126"
    rel = "history/bot_001/private/2000126.jsonl"
    _append(root / rel, [_user("m1", "3000001", "first", BASE + 1)])
    cache = tmp_path / "loader_cache.db"
    data = MohobotData(root, cache_path=cache)
    try:
        data.filtered_rows(sk)
        data.flush_cache()
    finally:
        data.close()
    with closing(sqlite3.connect(str(cache))) as conn, conn:
        file_id = conn.execute("SELECT id FROM files WHERE path = ?", (rel,)).fetchone()[0]
        conn.executemany(
            "INSERT INTO identities (file, identity, uid, is_user) VALUES (?, ?, '', 0)",
            [(file_id, f"mid:bulk-{i:06d}") for i in range(50000)],
        )
        rows = conn.execute(
            "SELECT identity, uid, is_user FROM identities WHERE file = ? "
            "ORDER BY identity, uid, is_user", (file_id,),
        )
        digest = LoaderCacheStore._identity_digest(rows)
        row = conn.execute(
            "SELECT " + ", ".join(_FILE_COLUMNS) + " FROM files WHERE path = ?", (rel,)
        ).fetchone()
        fields = {
            column: _normalize_digest_value(row[index])
            for index, column in enumerate(_FILE_COLUMNS)
        }
        fields["identities_digest"] = digest
        fields["files_digest"] = LoaderCacheStore._files_digest_from_fields(fields)
        conn.execute(
            "UPDATE files SET identities_digest = ?, files_digest = ? WHERE path = ?",
            (digest, fields["files_digest"], rel),
        )
    store = LoaderCacheStore(cache)
    store.open()
    try:
        tracemalloc.start()
        found, exempt = store.identity_sets(rel, ["mid:m1"], set())
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert found == {"mid:m1"}
        assert exempt == set()
        assert peak < 4_000_000, peak
    finally:
        store.close()
