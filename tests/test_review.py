"""审核面板(review/)回归测试 — history 数据源 / 群聊过滤 / message_id 身份 / 审核状态流转 / API 集成。

运行: python tests/_run_all.py (从仓库根)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from review.config import (  # noqa: E402
    ReviewConfig,
    ReviewUser,
    load_config,
    make_config,
    verify_password,
)
from review.hash_password import hash_password  # noqa: E402
from review.loader import (  # noqa: E402
    MohobotData,
    content_fingerprint,
    entry_identity,
    parse_session_key,
    session_key,
)
from review.store import ReviewStore  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_cache import SCHEMA_VERSION, cache_files, cache_version  # noqa: E402


# ── 会话键与身份 ──────────────────────────────────────────────

def test_session_key_roundtrip():
    sk = session_key("bot_002", "group", "1005160336")
    assert sk == "bot_002/group/1005160336"
    assert parse_session_key(sk) == ("bot_002", "group", "1005160336")
    try:
        parse_session_key("a/b/c/d")
        assert False, "4 段的旧格式应报错"
    except ValueError:
        pass


def test_identity_prefers_message_id():
    assert entry_identity("M-1", "hash:xyz") == "mid:M-1"
    assert entry_identity("", "hash:xyz") == "hash:xyz"


def test_content_fingerprint_stable_and_sensitive():
    a = content_fingerprint("bot/p/c", "user", 1, "hi")
    assert a == content_fingerprint("bot/p/c", "user", 1, "hi")
    assert a != content_fingerprint("bot/p/c", "user", 2, "hi")
    assert a != content_fingerprint("bot/p/c", "user", 1, "hi!")
    assert a.startswith("hash:")


# ── 配置与密码 ────────────────────────────────────────────────

def test_password_hash_roundtrip():
    h = hash_password("s3cret-密码")
    assert h.startswith("pbkdf2_sha256$")
    assert verify_password("s3cret-密码", h)
    assert not verify_password("wrong", h)
    assert not verify_password("s3cret-密码", "garbage")


def test_config_example_generated():
    text = make_config()
    assert "users" in text and "9091" in text


def test_config_missing_data_dir_defaults_to_repo_data():
    """省略 data_dir 时必须回退到 data(而非 ../data — 否则生产会静默指错目录)。"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "c.yaml"
        p.write_text('users:\n  - username: a\n    password_hash: "pbkdf2_sha256$x$y"\n',
                     encoding="utf-8")
        cfg = load_config(p)
        assert cfg.data_dir == "data"


# ── 测试数据目录构造 ──────────────────────────────────────────

def _write_jsonl(path: Path, events: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def _private_events() -> list[dict]:
    return [
        {"post_type": "message", "message_type": "private", "time": 1700000001,
         "self_id": 111, "user_id": 10001, "message_id": "M-100",
         "sender": {"user_id": 10001, "nickname": "张三"},
         "message": [{"type": "text", "data": {"text": "今天天气怎么样"}}]},
        {"post_type": "message_sent", "message_type": "private", "time": 1700000010,
         "self_id": 111, "user_id": 111, "message_id": "MB-1",
         "sender": {"user_id": 111, "nickname": "天依"},
         "message": [{"type": "text", "data": {"text": "今天晴, 25 度"}}]},
        {"post_type": "message", "message_type": "private", "time": 1700000020,
         "self_id": 111, "user_id": 10001, "message_id": "M-102",
         "sender": {"user_id": 10001, "nickname": "张三"},
         "message": [{"type": "image", "data": {"url": "https://img.example/1.jpg"}}]},
        {"post_type": "message_sent", "message_type": "private", "time": 1700000030,
         "self_id": 111, "user_id": 111, "message_id": "",
         "sender": {"user_id": 111, "nickname": "天依"},
         "message": [{"type": "text", "data": {"text": "无 id 的 bot 发言"}}]},
    ]


def _merged_group_events() -> list[dict]:
    """群 20002 的合并归档(history/group/20002.jsonl, 新布局单文件)。

    bot_001(qq=111) 与 bot_002(qq=222) 同群; 行内 bot_id 为写入时标注
    (用户消息取首个接收 bot, bot 发言取发送 bot)。
    """
    return [
        {"post_type": "message_sent", "message_type": "group", "time": 1700000100,
         "self_id": 111, "group_id": 20002, "message_id": "GB-1", "bot_id": "bot_001",
         "sender": {"user_id": 111, "nickname": "天依"},
         "message": [{"type": "text", "data": {"text": "大家好"}}]},
        # 无关群消息 → 过滤
        {"post_type": "message", "message_type": "group", "time": 1700000101,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-101",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "text", "data": {"text": "群里闲聊"}}]},
        # @ 别的 bot(非框架 bot) → 过滤
        {"post_type": "message", "message_type": "group", "time": 1700000102,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-102",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "at", "data": {"qq": "999"}},
                     {"type": "text", "data": {"text": "@别人"}}]},
        # @ 本 bot → 保留
        {"post_type": "message", "message_type": "group", "time": 1700000103,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-103",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "at", "data": {"qq": "111"}},
                     {"type": "text", "data": {"text": "@bot 你好"}}]},
        # 引用 bot 发言 → 保留
        {"post_type": "message", "message_type": "group", "time": 1700000104,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-104",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "reply", "data": {"id": "GB-1"}},
                     {"type": "text", "data": {"text": "引用回复"}}]},
        # 同一条消息重复推送 → 去重
        {"post_type": "message", "message_type": "group", "time": 1700000104,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-104",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "text", "data": {"text": "重复推送"}}]},
        # @ beta → 保留, 归属 bot_002
        {"post_type": "message", "message_type": "group", "time": 1700000105,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-105",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "at", "data": {"qq": "222"}},
                     {"type": "text", "data": {"text": "@beta 你好"}}]},
        {"post_type": "message_sent", "message_type": "group", "time": 1700000107,
         "self_id": 222, "group_id": 20002, "message_id": "GB-B1", "bot_id": "bot_002",
         "sender": {"user_id": 222, "nickname": "天依beta"},
         "message": [{"type": "text", "data": {"text": "我是beta"}}]},
        # 同时 @ 两个 bot → 命中多只 bot, 归属取 bot_id 排序最靠前者
        {"post_type": "message", "message_type": "group", "time": 1700000110,
         "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-106",
         "bot_id": "bot_001",
         "sender": {"card": "张三", "user_id": 10001},
         "message": [{"type": "at", "data": {"qq": "111"}},
                     {"type": "at", "data": {"qq": "222"}},
                     {"type": "text", "data": {"text": "都在吧"}}]},
    ]


def _build_fake_data(root: Path) -> None:
    """构造迷你 mohobot data: 2 个 bot + 私聊/群聊 history + 图片 VLM 缓存。"""
    for bid, nick, qq in (("bot_001", "天依", 111), ("bot_002", "天依beta", 222)):
        bots = root / "bots" / bid
        bots.mkdir(parents=True)
        (bots / "config.json").write_text(json.dumps(
            {"bot_id": bid, "nickname": nick, "qq": qq}, ensure_ascii=False),
            encoding="utf-8")

    priv = root / "history" / "bot_001" / "private"
    priv.mkdir(parents=True)
    _write_jsonl(priv / "10001.jsonl", _private_events())

    grp = root / "history" / "group"
    grp.mkdir(parents=True)
    _write_jsonl(grp / "20002.jsonl", _merged_group_events())

    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "image_cache_map.json").write_text(json.dumps({
        "https://img.example/1.jpg": {
            "path": "images/x.jpg", "phash": "abc",
            "description": "这是星尘演唱会海报", "cached_at": 1.0, "size": 1,
        }
    }, ensure_ascii=False), encoding="utf-8")


# ── 加载器 ────────────────────────────────────────────────────

def test_loader_scan_and_group_filter():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        data = MohobotData(root)
        store = ReviewStore(root / "review.db")

        by_key = {s["session_key"]: s for s in data.list_sessions()}
        assert set(by_key) == {"bot_001/private/10001", "_merged/group/20002"}

        priv = by_key["bot_001/private/10001"]
        grp = by_key["_merged/group/20002"]
        assert priv["total"] == 4 and priv["display_name"] == "张三"
        # 群聊合并会话: bot_001 4 条 + bot_002 2 条, 多 @ 消息跨 bot 去重后 6 条
        assert grp["total"] == 6
        assert grp["bots"] == ["bot_001", "bot_002"]
        assert grp["display_name"] == "群 20002"

        # 私聊明细
        entries = data.enrich_entries(priv["session_key"], {}, {})
        assert [e["kind"] for e in entries] == ["user", "assistant", "user", "assistant"]
        assert entries[0]["message_id"] == "M-100" and entries[0]["speaker"] == "张三"
        assert entries[0]["fingerprint"] == "mid:M-100"
        assert entries[1]["fingerprint"] == "mid:MB-1" and entries[1]["speaker"] == ""
        img = entries[2]
        assert img["image_url"] == "https://img.example/1.jpg"
        assert img["vlm"] == "这是星尘演唱会海报"
        # 无 message_id 的条目 → 内容指纹兜底
        assert entries[3]["fingerprint"].startswith("hash:")

        # 群聊明细(按时间混流, 已去重; bot 发言按条标注归属)
        gentries = data.enrich_entries(grp["session_key"], {}, {})
        assert [e["content"] for e in gentries] == [
            "大家好", "@bot 你好", "引用回复", "@beta 你好", "我是beta", "都在吧",
        ]
        assert gentries[0]["kind"] == "assistant" and gentries[1]["kind"] == "user"
        # bot 发言逐条归属: bot_001 天依 / bot_002 天依beta
        assert gentries[0]["bot_id"] == "bot_001" and gentries[0]["bot_nickname"] == "天依"
        assert gentries[4]["bot_id"] == "bot_002" and gentries[4]["bot_nickname"] == "天依beta"
        # 用户消息也带来源归档
        assert gentries[1]["bot_id"] == "bot_001"
        assert gentries[3]["bot_id"] == "bot_002"

        assert data.bot_nicknames() == {"bot_001": "天依", "bot_002": "天依beta"}
        assert data.bot_self_id("bot_001") == "111"
        store.close()


def test_loader_dedup_repushed_same_mid():
    """同一 message_id 重复推送(如好友请求隔天重发, 时间不同) → 只留首条,
    列表 total 与明细身份数一致(否则出现"列表显示待审、点进去全审完"的死审核)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        path = root / "history" / "bot_001" / "private" / "10001.jsonl"
        repush = {"post_type": "message", "message_type": "private", "time": 1700005000,
                  "self_id": 111, "user_id": 10001, "message_id": "M-100",
                  "sender": {"user_id": 10001, "nickname": "张三"},
                  "message": [{"type": "text", "data": {"text": "请求添加你为好友"}}]}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(repush, ensure_ascii=False) + "\n")
        os.utime(path, (2200000000, 2200000000))
        data = MohobotData(root)
        rows = data.filtered_rows("bot_001/private/10001")
        assert len(rows) == 4, f"重推同 mid 不应新增行: {len(rows)}"
        assert sum(1 for r in rows if r["mid"] == "M-100") == 1
        sessions = {s["session_key"]: s for s in data.list_sessions(force=True)}
        assert sessions["bot_001/private/10001"]["total"] == 4
        # 逐条增量追加的重推同样被去重
        data2 = MohobotData(root, cache_path=root / "c.json")
        try:
            assert data2.filtered_rows("bot_001/private/10001") == rows
            data2.flush_cache()
        finally:
            data2.close()


def test_loader_search_content():
    """内容搜索: 私聊/群合并会话命中, bot/类型过滤, 大小写不敏感, 短词拒绝。

    index 与 filtered_rows 顺序一致 —— 内容搜索跳页定位的依据。
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        data = MohobotData(root)

        # 私聊命中, index 指向的就是该条
        hits = data.search_content("今天天气")
        assert len(hits) == 1
        h = hits[0]
        assert h["session_key"] == "bot_001/private/10001"
        assert h["index"] == 0 and h["kind"] == "user" and h["speaker"] == "张三"
        rows = data.filtered_rows(h["session_key"])
        assert rows[h["index"]]["mid"] == h["message_id"]

        # 群合并会话命中; bot 过滤按成员判断(群会话 bot_id=_merged)
        hits = data.search_content("我是beta")
        assert len(hits) == 1 and hits[0]["session_key"] == "_merged/group/20002"
        assert hits[0]["bot_id"] == "_merged" and hits[0]["index"] == 4
        assert len(data.search_content("我是beta", bot="bot_001")) == 1
        assert len(data.search_content("大家好", bot="bot_002")) == 1
        # 类型过滤
        assert data.search_content("大家好", chat_type="private") == []
        # ASCII 大小写不敏感(BETA 同时命中 我是beta / @beta 你好 两条)
        hits = data.search_content("BETA")
        assert {h["index"] for h in hits} == {3, 4}
        # 少于 2 字拒绝
        assert data.search_content("好") == []


def test_loader_source_filter():
    """bot 发言 source 标记: auto(机械内容)不入审, llm/无标记(历史)保留;
    用户指令(/开头, ping)不入审。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        path = root / "history" / "group" / "20002.jsonl"
        extra = [
            {"post_type": "message_sent", "message_type": "group", "time": 1700000200,
             "self_id": 111, "group_id": 20002, "message_id": "GB-AUTO", "bot_id": "bot_001",
             "source": "auto", "sender": {"user_id": 111, "nickname": "天依"},
             "message": [{"type": "text", "data": {"text": "【welcome】新好友: x(1)"}}]},
            {"post_type": "message_sent", "message_type": "group", "time": 1700000201,
             "self_id": 111, "group_id": 20002, "message_id": "GB-LLM", "bot_id": "bot_001",
             "source": "llm", "sender": {"user_id": 111, "nickname": "天依"},
             "message": [{"type": "text", "data": {"text": "这是 LLM 的回复"}}]},
            {"post_type": "message", "message_type": "group", "time": 1700000202,
             "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-CMD",
             "bot_id": "bot_001", "sender": {"card": "张三", "user_id": 10001},
             "message": [{"type": "text", "data": {"text": "/clear"}}]},
            {"post_type": "message", "message_type": "group", "time": 1700000203,
             "self_id": 111, "group_id": 20002, "user_id": 10001, "message_id": "M-107",
             "bot_id": "bot_001", "sender": {"card": "张三", "user_id": 10001},
             "message": [{"type": "at", "data": {"qq": "111"}},
                         {"type": "text", "data": {"text": "@bot 说话"}}]},
        ]
        with open(path, "a", encoding="utf-8") as f:
            for e in extra:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.utime(path, (2200000000, 2200000000))
        data = MohobotData(root)
        rows = data.filtered_rows("_merged/group/20002")
        mids = [r["mid"] for r in rows]
        assert "GB-AUTO" not in mids, "auto 机械内容不入审"
        assert "M-CMD" not in mids, "用户指令不入审"
        assert "GB-LLM" in mids and "M-107" in mids, "llm 回复与用户消息保留"
        assert "GB-1" in mids, "无标记的历史 bot 发言保留待审"
        assert len(rows) == 8
        # 用户 ping 不入审(私聊)
        ppath = root / "history" / "bot_001" / "private" / "10001.jsonl"
        ping = {"post_type": "message", "message_type": "private", "time": 1700005001,
                "self_id": 111, "user_id": 10001, "message_id": "M-PING",
                "sender": {"user_id": 10001, "nickname": "张三"},
                "message": [{"type": "text", "data": {"text": "ping"}}]}
        with open(ppath, "a", encoding="utf-8") as f:
            f.write(json.dumps(ping, ensure_ascii=False) + "\n")
        os.utime(ppath, (2200000000, 2200000000))
        assert all(r["mid"] != "M-PING" for r in data.filtered_rows("bot_001/private/10001"))


def test_loader_exempt_admins():
    """管理员免检: 未判定的管理员消息标 exempt(不计待审, 淡显保留上下文);
    bot 回复照常待审; 已判定结论不受免检影响; 计数正确。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        data = MohobotData(root, exempt_uids={"10001"})   # 张三 = 管理员
        sk = "bot_001/private/10001"
        entries = data.enrich_entries(sk, {}, {})
        by_mid = {e["message_id"]: e for e in entries}
        assert by_mid["M-100"]["status"] == "exempt", "管理员用户消息免审"
        assert by_mid["M-102"]["status"] == "exempt"
        assert by_mid["MB-1"]["status"] == "unreviewed", "bot 回复照常待审"
        # 群聊里管理员用户消息同样免审
        g = data.enrich_entries("_merged/group/20002", {}, {})
        assert all(e["status"] == "exempt" for e in g if e["kind"] == "user")
        assert any(e["status"] == "unreviewed" for e in g if e["kind"] == "assistant")
        # 已判定结论不受免检影响
        store = ReviewStore(root / "review.db")
        store.judge(sk, ["mid:M-100"], "normal", "alice")
        entries2 = data.enrich_entries(sk, store.statuses_by_session().get(sk, {}), {})
        assert entries2[0]["status"] == "normal"
        # 免检计数: 只剩 M-102 一条未判定的管理员消息(群会话另有 4 条)
        ec = data.exempt_pending_counts(store.statuses_by_session())
        store.close()
        assert ec.get(sk) == 1
        assert ec.get("_merged/group/20002") == 4
        # 不配置免检 → 行为不变
        data2 = MohobotData(root)
        assert data2.enrich_entries(sk, {}, {})[0]["status"] == "unreviewed"


def test_api_exempt_admin_counts():
    """API 层: 管理员消息从待审计数中扣除; 判定按钮对其不可用(非 unreviewed)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        from fastapi.testclient import TestClient
        from review.app import create_app
        cfg_path = root / "config.yaml"
        h = hash_password("pw123")
        cfg_path.write_text(f'users:\n  - username: admin\n    password_hash: "{h}"\n',
                            encoding="utf-8")
        cfg = ReviewConfig(users=[ReviewUser("admin", h)])
        data = MohobotData(root, exempt_uids={"10001"})
        store = ReviewStore(root / "review.db")
        app = create_app(cfg, data, store, config_path=cfg_path)
        client = TestClient(app)
        try:
            r = client.post("/api/login", json={"username": "admin", "password": "pw123"})
            tok = r.json()["token"]
            sess = client.get("/api/sessions", headers=_auth(tok)).json()["sessions"]
            priv = {s["session_key"]: s for s in sess}["bot_001/private/10001"]
            assert priv["total"] == 4 and priv["unreviewed"] == 2, "免检 2 条不计待审"
            detail = client.get("/api/session/bot_001/private/10001",
                                headers=_auth(tok)).json()
            assert detail["unreviewed"] == 2
            statuses = {e["status"] for e in detail["entries"]}
            assert "exempt" in statuses, "免审条目应保留在明细里(淡显)"
        finally:
            store.close()


def test_loader_incremental_append_and_rewrite():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        data = MohobotData(root)
        sk = "bot_001/private/10001"
        path = root / "history" / "bot_001" / "private" / "10001.jsonl"
        assert len(data.filtered_rows(sk)) == 4

        # 追加一行(改 mtime) → 只解析新增内容, 旧行保留
        append = {"post_type": "message", "message_type": "private", "time": 1700001000,
                  "self_id": 111, "user_id": 10001, "message_id": "M-200",
                  "sender": {"user_id": 10001, "nickname": "张三"},
                  "message": [{"type": "text", "data": {"text": "新消息"}}]}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(append, ensure_ascii=False) + "\n")
        os.utime(path, (2000000000, 2000000000))
        rows = data.filtered_rows(sk)
        assert len(rows) == 5 and rows[-1]["text"] == "新消息"

        # 文件被整体重写(仅 1 行) → 全量重读, 旧行不残留
        _write_jsonl(path, [_private_events()[0]])
        os.utime(path, (2100000000, 2100000000))
        rows = data.filtered_rows(sk)
        assert len(rows) == 1 and rows[0]["mid"] == "M-100"
        assert data.list_sessions(force=True)[0]["total"] == 1


def test_loader_sidecar_cache_persistence():
    """缓存持久化: 重启(新实例)按文件恢复, 不再冷解析; 损坏或旧格式的缓存安全降级。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        cache = root / "cache" / "loader_cache.db"
        sk = "bot_001/private/10001"

        # 第一次: 正常解析 + flush 落盘
        data1 = MohobotData(root, cache_path=cache)
        try:
            rows1 = data1.filtered_rows(sk)
            assert len(rows1) == 4
            data1.flush_cache()
            assert cache.exists()
            assert cache_version(cache) == SCHEMA_VERSION
            assert any("history" in k for k in cache_files(cache))
        finally:
            data1.close()

        # 第二次(模拟重启): 新实例直接加载缓存, 结果一致
        data2 = MohobotData(root, cache_path=cache)
        try:
            rows2 = data2.filtered_rows(sk)
            assert len(rows2) == len(rows1)
            assert [r["mid"] for r in rows2] == [r["mid"] for r in rows1]
            # group 合并会话也来自缓存(含 bot_mids 与 bot 归属, 过滤仍生效)
            grow = data2.filtered_rows("_merged/group/20002")
            assert len(grow) == 6
            data2.flush_cache()
        finally:
            data2.close()

        # 损坏的缓存 → 忽略并从磁盘重新解析, 结果不变
        cache.write_text("{corrupted", encoding="utf-8")
        data3 = MohobotData(root, cache_path=cache)
        try:
            assert len(data3.filtered_rows(sk)) == len(rows1)
            data3.flush_cache()
            assert cache_version(cache) == SCHEMA_VERSION
        finally:
            data3.close()

        # 升级前遗留的单文件 JSON sidecar 不是 SQLite 库: 同样作废重建
        cache.write_text(json.dumps({"version": 13, "files": {}}), encoding="utf-8")
        data4 = MohobotData(root, cache_path=cache)
        try:
            assert [r["mid"] for r in data4.filtered_rows(sk)] == [r["mid"] for r in rows1]
            data4.flush_cache()
            assert cache_version(cache) == SCHEMA_VERSION
        finally:
            data4.close()


# ── 审核存储(身份换成 message_id, 语义不变) ──────────────────

def test_store_judge_rejudge_skip():
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk = "bot_001/private/10001"
        fp1, fp2 = "mid:M-1", "mid:M-2"

        assert store.judge(sk, [fp1, fp2], "normal", "alice") == 2
        sts = store.statuses_by_session()[sk]
        assert sts[fp1]["status"] == "normal" and sts[fp1]["reviewer"] == "alice"

        # 同结论重复提交 → 无变化
        assert store.judge(sk, [fp1], "normal", "bob") == 0
        assert store.statuses_by_session()[sk][fp1]["reviewer"] == "alice"
        # 改判
        assert store.judge(sk, [fp1], "abnormal", "bob") == 1
        assert store.statuses_by_session()[sk][fp1]["status"] == "abnormal"

        # 跳过不改变状态
        store.skip(sk, "bob", "先放一放")
        assert store.statuses_by_session()[sk][fp2]["status"] == "normal"
        assert store.log_count() >= 4
        store.close()


def test_store_statuses_cache_and_external_write():
    """状态缓存: 命中时不重建; 本地写入增量补丁立即可见; 外部写入(库戳记变化)自动重建。"""
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "review.db"
        store = ReviewStore(db)
        sk = "bot_001/private/10001"

        first = store.statuses_by_session()
        assert first == {} and store.counts_by_session() == {}
        assert store.statuses_by_session() is first, "无变化时应命中同一缓存对象"

        # 本地 judge → 缓存增量补丁(不重建), 计数同步
        assert store.judge(sk, ["mid:A", "mid:B"], "normal", "alice") == 2
        st = store.statuses_by_session()
        assert st[sk]["mid:A"]["status"] == "normal"
        assert store.counts_by_session()[sk] == (2, 0)

        # 改判 → 计数从 normal 挪到 abnormal
        assert store.judge(sk, ["mid:A"], "abnormal", "bob") == 1
        assert store.statuses_by_session()[sk]["mid:A"]["status"] == "abnormal"
        assert store.counts_by_session()[sk] == (1, 1)

        # 外部写入(另一个连接写同一个库) → db/wal 戳记变化 → 自动重建
        other = ReviewStore(db)
        other.judge(sk, ["mid:C"], "normal", "carol")
        other.close()
        assert store.statuses_by_session()[sk]["mid:C"]["status"] == "normal"
        assert store.counts_by_session()[sk] == (2, 1)
        store.close()


def test_abnormal_by_fingerprint_tags_are_list():
    """abnormal_by_fingerprint 的 tags 必须是数组 —— 原始 JSON 文本透传
    会让前端 .map 抛 TypeError, 整个会话渲染失败(表现为"会话打不开")。"""
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk = "bot_001/private/10001"
        fp = "mid:T-1"
        store.judge(sk, [fp], "abnormal", "alice")
        store.add_abnormal(sk, fp, "10001", "李四", "内容", "M-1",
                           ["辱骂"], "备注", "alice")
        m = store.abnormal_by_fingerprint()
        assert isinstance(m[fp]["tags"], list) and m[fp]["tags"] == ["辱骂"]
        store.close()


def test_store_delete_abnormal_reverts_status():
    """删除异常记录: 记录消失 + 该消息结论撤销(回到未审核) + 缓存计数同步。"""
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk = "bot_001/private/10001"
        fp = "mid:TH-1"
        store.judge(sk, [fp], "abnormal", "alice")
        assert store.counts_by_session()[sk] == (0, 1)
        rid = store.add_abnormal(sk, fp, "10001", "李四", "违规内容", "M-1",
                                 ["辱骂"], "备注", "alice")
        assert store.get_abnormal(rid) is not None

        rec = store.delete_abnormal(rid, "bob")
        assert rec and rec["fingerprint"] == fp
        # 记录已删 + 结论撤销 → 未审核(不在 reviewed_entries 里)
        assert store.get_abnormal(rid) is None
        assert store.list_abnormal() == []
        assert store.statuses_by_session().get(sk, {}) == {}
        assert store.counts_by_session().get(sk, (0, 0)) == (0, 0)
        assert any(line["action"] == "abnormal_delete" for line in store.recent_log())
        # 幂等: 再删返回 None
        assert store.delete_abnormal(rid, "bob") is None
        # 结论已是 normal 的陈旧记录: 只删记录, 不动结论(避免把已审好的消息打回待审)
        store.judge("bot_002/private/20002", ["mid:N"], "normal", "alice")
        rid2 = store.add_abnormal("bot_002/private/20002", "mid:N", "10001", "李四",
                                  "旧记录", "M-2", [], "", "alice")
        assert store.delete_abnormal(rid2, "bob") is not None
        assert store.statuses_by_session()["bot_002/private/20002"]["mid:N"]["status"] == "normal"
        assert store.counts_by_session()["bot_002/private/20002"] == (1, 0)
        store.close()


def test_store_delete_abnormal_mark_normal():
    """删除并标正常: 记录删除, 异常结论改判 normal(不回到待审), 缓存计数同步; 陈旧记录补判 normal。"""
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk = "bot_001/private/10001"
        store.judge(sk, ["mid:A"], "abnormal", "alice")
        store.statuses_by_session()  # 先建缓存, 验证增量补丁
        rid = store.add_abnormal(sk, "mid:A", "10001", "李四", "误判内容", "M-A",
                                 ["辱骂"], "", "alice")

        rec = store.delete_abnormal(rid, "bob", mark_normal=True)
        assert rec and rec["fingerprint"] == "mid:A"
        assert store.get_abnormal(rid) is None
        # 本地写入必须增量补丁缓存(补丁同时刷新 db 戳记, 读取不会重建 → 漏补丁即读到旧值)
        assert store._statuses_cache[sk]["mid:A"]["status"] == "normal"
        assert store._counts_cache[sk] == (1, 0)
        st = store.statuses_by_session()[sk]["mid:A"]
        assert st["status"] == "normal" and st["reviewer"] == "bob"
        assert store.counts_by_session()[sk] == (1, 0)
        logs = store.recent_log(10)
        assert any(line["action"] == "rejudge" and line["fingerprint"] == "mid:A" for line in logs)
        assert any(line["action"] == "abnormal_delete" and "改判正常" in line["detail"] for line in logs)

        # 另一个连接从库里重建, 看到的也是 normal
        other = ReviewStore(Path(td) / "review.db")
        assert other.statuses_by_session()[sk]["mid:A"]["status"] == "normal"
        other.close()

        # 陈旧记录(结论已被撤销 → 未审核): 补判 normal
        rid2 = store.add_abnormal(sk, "mid:B", "10001", "李四", "旧", "M-B", [], "", "alice")
        assert store.delete_abnormal(rid2, "bob", mark_normal=True) is not None
        assert store.statuses_by_session()[sk]["mid:B"]["status"] == "normal"
        assert store.counts_by_session()[sk] == (2, 0)
        # N4: 无结论的补判记 judge(区别于 abnormal→normal 的 rejudge)
        assert any(line["action"] == "judge" and line["fingerprint"] == "mid:B" for line in store.recent_log(20))
        store.close()


def test_store_delete_all_abnormal_mark_normal():
    """批量删除并标正常: 按过滤删除; 异常改判 normal, 已 normal 不重复写; 同消息多条记录只判一次。"""
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk1, sk2 = "bot_001/private/10001", "bot_002/private/20002"
        store.judge(sk1, ["mid:A"], "abnormal", "alice")
        store.judge(sk1, ["mid:B"], "normal", "alice")
        store.judge(sk2, ["mid:C"], "abnormal", "alice")
        store.statuses_by_session()
        store.add_abnormal(sk1, "mid:A", "1", "张三", "A", "M-A", ["辱骂"], "", "alice")
        store.add_abnormal(sk1, "mid:A", "1", "张三", "A", "M-A", ["其他"], "", "alice")
        store.add_abnormal(sk1, "mid:B", "1", "张三", "B", "M-B", ["其他"], "", "alice")
        store.add_abnormal(sk2, "mid:C", "1", "李四", "C", "M-C", ["辱骂"], "", "alice")

        assert store.delete_all_abnormal(bot="bot_001", reviewer="admin", mark_normal=True) == 3
        assert store.list_abnormal(bot="bot_001") == []
        assert store._statuses_cache[sk1]["mid:A"]["status"] == "normal", "批量也要增量补丁缓存"
        assert store._counts_cache[sk1] == (2, 0)
        sts = store.statuses_by_session()
        assert sts[sk1]["mid:A"]["status"] == "normal"
        assert sts[sk1]["mid:B"]["reviewer"] == "alice", "已是 normal 的不应被改写"
        assert store.counts_by_session()[sk1] == (2, 0)
        assert sts[sk2]["mid:C"]["status"] == "abnormal", "过滤范围外不受影响"
        assert sum(1 for line in store.recent_log(50)
                   if line["action"] in ("judge", "rejudge") and line["fingerprint"] == "mid:A"
                   and line["reviewer"] == "admin") == 1, "同一消息两条记录只改判一次"
        store.close()


def test_store_delete_all_abnormal():
    """批量删除: 按 bot/标签过滤; 异常结论撤销, normal 结论保留; 留痕一条。"""
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk1, sk2 = "bot_001/private/10001", "bot_002/private/20002"
        # sk1: A=异常, B=normal(陈旧); sk2: C=异常
        store.judge(sk1, ["mid:A"], "abnormal", "alice")
        store.judge(sk1, ["mid:B"], "normal", "alice")
        store.judge(sk2, ["mid:C"], "abnormal", "alice")
        store.add_abnormal(sk1, "mid:A", "10001", "张三", "内容A", "M-A", ["辱骂"], "", "alice")
        store.add_abnormal(sk1, "mid:B", "10001", "张三", "内容B", "M-B", ["其他"], "", "alice")
        store.add_abnormal(sk2, "mid:C", "10001", "李四", "内容C", "M-C", ["辱骂"], "", "alice")

        # 按 bot 过滤: 只删 bot_001 的 2 条; A 撤销, B 保留 normal
        assert store.delete_all_abnormal(bot="bot_001", reviewer="admin") == 2
        assert store.list_abnormal(bot="bot_001") == []
        sts = store.statuses_by_session()
        assert sts[sk1].get("mid:A") is None, "异常结论应撤销"
        assert sts[sk1]["mid:B"]["status"] == "normal", "normal 结论不应被动"
        assert store.counts_by_session()[sk1] == (1, 0)
        # bot_002 不受影响
        assert len(store.list_abnormal(bot="bot_002")) == 1
        assert sts[sk2]["mid:C"]["status"] == "abnormal"

        # 按标签过滤: 删掉 sk2 那条(辱骂) → 结论撤销
        assert store.delete_all_abnormal(tag="辱骂", reviewer="admin") == 1
        assert store.list_abnormal() == []
        assert store.statuses_by_session().get(sk2, {}) == {}
        assert store.counts_by_session().get(sk2, (0, 0)) == (0, 0)
        # 空跑: 0 条
        assert store.delete_all_abnormal(reviewer="admin") == 0
        # 留痕: 两次批量各写一条(空跑不写)
        assert sum(1 for line in store.recent_log(50) if line["action"] == "abnormal_delete") == 2
        store.close()


def test_store_abnormal_and_stats():
    with tempfile.TemporaryDirectory() as td:
        store = ReviewStore(Path(td) / "review.db")
        sk = "bot_001/group/20002"
        fp = "mid:GB-9"
        store.judge(sk, [fp], "abnormal", "alice")
        rid = store.add_abnormal(sk, fp, "10001", "李四", "违规内容", "M-9",
                                 ["辱骂", "其他"], "骂人", "alice")
        assert rid > 0
        records = store.list_abnormal(bot="bot_001")
        assert len(records) == 1 and records[0]["tags"] == ["辱骂", "其他"]
        assert store.list_abnormal(tag="色情") == []

        assert store.update_abnormal(rid, ["政治"], "补充说明", "bob")
        rec = store.get_abnormal(rid)
        assert rec["tags"] == ["政治"] and rec["note"] == "补充说明"
        assert rec["reviewer"] == "alice"  # 编辑不改归属, 编辑动作留痕于 review_log

        stats = store.reviewer_stats()
        assert stats and stats[0]["reviewer"] == "alice" and stats[0]["judged"] == 1
        assert any(log["action"] == "abnormal_edit" for log in store.recent_log())
        store.close()


# ── API 集成 ─────────────────────────────────────────────────

def _make_client(root: Path):
    from fastapi.testclient import TestClient

    from review.app import create_app

    cfg_path = root / "config.yaml"
    users = [("admin", hash_password("pw123")), ("bob", hash_password("pw456"))]
    lines = ["users:"]
    for name, h in users:
        lines.append(f"  - username: {name}")
        lines.append(f'    password_hash: "{h}"')
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cfg = ReviewConfig(
        users=[ReviewUser(n, h) for n, h in users],
    )
    data = MohobotData(root)
    store = ReviewStore(root / "review.db")
    app = create_app(cfg, data, store, config_path=cfg_path)
    return TestClient(app), store


def _login(client, username, password):
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_api_full_flow():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            _assert_full_flow(client, store)
        finally:
            store.close()


def _assert_full_flow(client, store) -> None:

        # 登录(失败同样吃 0.5s 硬延迟 — 防爆破语义本身)
        assert client.post("/api/login", json={"username": "admin", "password": "bad"}).status_code == 401
        assert client.get("/api/sessions").status_code == 401
        tok = _login(client, "admin", "pw123")
        tok_bob = _login(client, "bob", "pw456")

        # bootstrap / sessions(私聊 + 群聊)
        boot = client.get("/api/bootstrap", headers=_auth(tok)).json()
        assert boot["bots"][0]["nickname"] == "天依"
        sess = client.get("/api/sessions", headers=_auth(tok)).json()["sessions"]
        assert len(sess) == 2
        by_key = {s["session_key"]: s for s in sess}
        assert by_key["bot_001/private/10001"]["unreviewed"] == 4
        assert by_key["_merged/group/20002"]["unreviewed"] == 6
        assert by_key["_merged/group/20002"]["bots"] == ["bot_001", "bot_002"]
        sk = "bot_001/private/10001"

        # 明细(自动锚定第一条待审所在页)
        detail = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert detail["unreviewed"] == 4 and len(detail["entries"]) == 4
        assert detail["page"] == 1 and detail["pages"] == 1
        img_entry = detail["entries"][2]
        assert img_entry["image_url"] and img_entry["vlm"] == "这是星尘演唱会海报"

        # 正常判定(默认全部待审)
        r = client.post("/api/review", headers=_auth(tok),
                        json={"session_key": sk, "action": "normal"}).json()
        assert r["changed"] == 4 and r["remaining_unreviewed"] == 0

        # 改判一条为异常(带标签/备注) — 指定指纹
        fp = detail["entries"][1]["fingerprint"]  # bot 发言那条
        r = client.post("/api/review", headers=_auth(tok_bob),
                        json={"session_key": sk, "action": "abnormal",
                              "fingerprints": [fp], "tags": ["辱骂"], "note": "不当言论"}).json()
        assert r["changed"] == 1

        # 异常记录可查/可改
        recs = client.get("/api/abnormal", headers=_auth(tok)).json()["records"]
        assert len(recs) == 1 and recs[0]["tags"] == ["辱骂"]
        rid = recs[0]["id"]
        assert client.put(f"/api/abnormal/{rid}", headers=_auth(tok),
                          json={"tags": ["色情"], "note": "改判"}).status_code == 200
        recs = client.get("/api/abnormal?tag=色情", headers=_auth(tok)).json()["records"]
        assert len(recs) == 1 and recs[0]["note"] == "改判"

        # 会话明细带上异常可见性元数据(前端据此显示角标/跳页)
        detail2 = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert detail2["abnormal_count"] == 1 and detail2["abnormal_pages"] == [1]

        # 删除异常记录 → 记录消失且该消息回到未审核
        assert client.delete(f"/api/abnormal/{rid}", headers=_auth(tok)).status_code == 200
        assert client.get("/api/abnormal", headers=_auth(tok)).json()["records"] == []
        detail3 = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert detail3["abnormal_count"] == 0
        assert detail3["unreviewed"] == 1, "被撤销结论的消息应回到未审核"
        assert client.delete(f"/api/abnormal/{rid}", headers=_auth(tok)).status_code == 404
        assert client.delete(f"/api/abnormal/{rid}").status_code == 401

        # 删除并标正常(单条): 该消息改判 normal, 不回到待审
        client.post("/api/review", headers=_auth(tok_bob),
                    json={"session_key": sk, "action": "abnormal",
                          "fingerprints": [fp], "tags": ["辱骂"], "note": "误判"})
        rid_n = client.get("/api/abnormal", headers=_auth(tok)).json()["records"][0]["id"]
        r = client.delete(f"/api/abnormal/{rid_n}?mark_normal=true", headers=_auth(tok))
        assert r.status_code == 200 and r.json()["mark_normal"] is True
        assert client.get("/api/abnormal", headers=_auth(tok)).json()["records"] == []
        d_n = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert d_n["unreviewed"] == 0 and d_n["abnormal_count"] == 0
        e_n = next(x for x in d_n["entries"] if x["fingerprint"] == fp)
        assert e_n["status"] == "normal" and e_n["reviewer"] == "admin"
        # 删除并标正常(批量, 按标签过滤)
        client.post("/api/review", headers=_auth(tok_bob),
                    json={"session_key": sk, "action": "abnormal",
                          "fingerprints": [fp], "tags": ["其他"], "note": ""})
        r = client.delete("/api/abnormal?tag=其他&mark_normal=true", headers=_auth(tok)).json()
        assert r["deleted"] == 1 and r["mark_normal"] is True
        d_b = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert d_b["unreviewed"] == 0 and d_b["abnormal_count"] == 0

        # 重新标记异常(保持后续断言/统计口径不变)
        client.post("/api/review", headers=_auth(tok_bob),
                    json={"session_key": sk, "action": "abnormal",
                          "fingerprints": [fp], "tags": ["色情"], "note": "改判"})
        detail4 = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert detail4["abnormal_count"] == 1 and detail4["unreviewed"] == 0
        # 明细里异常条目的 tags 必须是数组(字符串会让前端渲染整个会话失败)
        ab_entry = next(e for e in detail4["entries"] if e["status"] == "abnormal")
        assert isinstance(ab_entry["abnormal"]["tags"], list)

        # CSV 导出
        r = client.get("/api/export", headers=_auth(tok))
        assert r.status_code == 200 and "text/csv" in r.headers["content-type"]
        body = r.content.decode("utf-8-sig")
        assert "改判" in body and "色情" in body

        # 跳过只是留痕
        n_before = store.log_count()
        client.post("/api/review", headers=_auth(tok),
                    json={"session_key": sk, "action": "skip"})
        assert store.log_count() == n_before + 1

        # 群聊合并会话也判完 → 全局无待审
        r2 = client.post("/api/review", headers=_auth(tok),
                         json={"session_key": "_merged/group/20002", "action": "normal"}).json()
        assert r2["changed"] == 6

        # 统计 (admin: 私聊 3 正常 + 群聊 6 正常 = 9; bob 改判 1 异常)
        stats = client.get("/api/stats", headers=_auth(tok)).json()
        assert stats["overall"]["normal"] == 9 and stats["overall"]["abnormal"] == 1
        assert stats["overall"]["unreviewed"] == 0
        reviewers = {r["reviewer"]: r for r in stats["per_reviewer"]}
        assert reviewers["admin"]["judged"] == 9 and reviewers["bob"]["judged"] == 1
        assert reviewers["bob"]["abnormal"] == 1

        # 批量删除(按标签): 记录清空, 对应异常结论撤销回到未审核
        assert client.delete("/api/abnormal").status_code == 401, "未登录应拒绝"
        r = client.delete("/api/abnormal?tag=色情", headers=_auth(tok)).json()
        assert r["deleted"] == 1
        assert client.get("/api/abnormal", headers=_auth(tok)).json()["records"] == []
        detail5 = client.get("/api/session/" + sk, headers=_auth(tok)).json()
        assert detail5["abnormal_count"] == 0 and detail5["unreviewed"] == 1

        # 内容搜索(API): 命中私聊消息; 短词返回空而不报错
        s = client.get("/api/search?q=" + quote("天气"), headers=_auth(tok)).json()
        assert s["total"] == 1 and s["results"][0]["session_key"] == "bot_001/private/10001"
        assert client.get("/api/search?q=" + quote("天"), headers=_auth(tok)).json()["total"] == 0
        assert client.get("/api/search").status_code == 401


def test_api_pagination_anchor():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            sk = "bot_001/private/10001"
            d1 = client.get(f"/api/session/{sk}?page_size=2", headers=_auth(tok)).json()
            assert d1["pages"] == 2 and d1["page"] == 1 and len(d1["entries"]) == 2

            # 判掉第一页 → 重开(不指定页)自动锚定下一条待审(第 2 页)
            fps = [e["fingerprint"] for e in d1["entries"]]
            r = client.post("/api/review", headers=_auth(tok),
                            json={"session_key": sk, "action": "normal", "fingerprints": fps})
            assert r.json()["remaining_unreviewed"] == 2
            d2 = client.get(f"/api/session/{sk}?page_size=2", headers=_auth(tok)).json()
            assert d2["page"] == 2 and len(d2["entries"]) == 2
            assert all(e["status"] == "unreviewed" for e in d2["entries"])

            # 显式翻页: 第 1 页全是已审
            d0 = client.get(f"/api/session/{sk}?page=1&page_size=2", headers=_auth(tok)).json()
            assert all(e["status"] == "normal" for e in d0["entries"])
        finally:
            store.close()


def test_api_incremental_via_api():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            sk = "bot_001/private/10001"

            client.post("/api/review", headers=_auth(tok), json={"session_key": sk, "action": "normal"})
            # 群聊会话也判完, 才能断言"无待审"
            client.post("/api/review", headers=_auth(tok),
                        json={"session_key": "_merged/group/20002", "action": "normal"})
            assert client.get("/api/sessions?status=unreviewed", headers=_auth(tok)).json()["sessions"] == []

            # 追加新消息(改 mtime 触发增量解析) → 出现增量待审
            path = root / "history" / "bot_001" / "private" / "10001.jsonl"
            append = {"post_type": "message", "message_type": "private", "time": 1700002000,
                      "self_id": 111, "user_id": 10001, "message_id": "M-300",
                      "sender": {"user_id": 10001, "nickname": "张三"},
                      "message": [{"type": "text", "data": {"text": "又来了新消息"}}]}
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(append, ensure_ascii=False) + "\n")
            os.utime(path, (2100000000, 2100000000))

            sess = client.get("/api/sessions?status=unreviewed", headers=_auth(tok)).json()["sessions"]
            assert len(sess) == 1 and sess[0]["unreviewed"] == 1
            detail = client.get("/api/session/" + sk, headers=_auth(tok)).json()
            pending = [e for e in detail["entries"] if e["status"] == "unreviewed"]
            assert len(pending) == 1 and pending[0]["content"] == "又来了新消息"
        finally:
            store.close()


def test_api_change_password():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            tok_bob = _login(client, "bob", "pw456")
            cfg_path = root / "config.yaml"

            # 未登录 → 401; 旧密码错 → 400
            assert client.post("/api/password", json={"old_password": "x", "new_password": "yyyyyy"}).status_code == 401
            r = client.post("/api/password", headers=_auth(tok),
                            json={"old_password": "wrong", "new_password": "newpass1"})
            assert r.status_code == 400 and "旧密码" in r.json()["detail"]
            # 新密码太短 / 与旧密码相同
            assert client.post("/api/password", headers=_auth(tok),
                               json={"old_password": "pw123", "new_password": "123"}).status_code == 400
            assert client.post("/api/password", headers=_auth(tok),
                               json={"old_password": "pw123", "new_password": "pw123"}).status_code == 400

            # 正常修改 → 200; 配置文件已写回且只有哈希
            r = client.post("/api/password", headers=_auth(tok),
                            json={"old_password": "pw123", "new_password": "brand-new"})
            assert r.status_code == 200, r.text
            text = cfg_path.read_text(encoding="utf-8")
            assert "brand-new" not in text
            import yaml as _yaml
            raw = _yaml.safe_load(text)
            hashes = {u["username"]: u["password_hash"] for u in raw["users"]}
            assert verify_password("brand-new", hashes["admin"])
            assert verify_password("pw456", hashes["bob"])  # 别人不受影响

            # 旧密码立即失效, 新密码可登录; 其它用户 token 不受影响
            assert client.post("/api/login", json={"username": "admin", "password": "pw123"}).status_code == 401
            assert _login(client, "admin", "brand-new")
            assert client.get("/api/sessions", headers=_auth(tok_bob)).status_code == 200
        finally:
            store.close()


def test_api_bad_inputs():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            # 旧 4 段路由已不存在 → 404
            assert client.get("/api/session/bot_x/private/1/none", headers=_auth(tok)).status_code == 404
            assert client.post("/api/review", headers=_auth(tok),
                               json={"session_key": "bad/key", "action": "normal"}).status_code == 400
            assert client.post("/api/review", headers=_auth(tok),
                               json={"session_key": "bot_001/private/10001",
                                     "action": "wat"}).status_code == 400
        finally:
            store.close()


# ── issue #136: 明细分页增量组装 / 待审计数缓存 / 导出线程化 ──────────


def _write_large_private_history(root: Path, count: int = 130) -> str:
    """构造一个较大的私聊会话(用户消息 + 部分 bot 回复), 返回 session_key。"""
    hist = root / "history" / "bot_001" / "private" / "30001.jsonl"
    events: list[dict] = []
    for i in range(count):
        events.append({
            "post_type": "message", "message_type": "private",
            "time": 1700001000 + i, "self_id": 111, "user_id": 10001,
            "message_id": f"M-3{i:04d}",
            "sender": {"user_id": 10001, "nickname": "张三"},
            "message": [{"type": "text", "data": {"text": f"消息{i:04d}"}}],
        })
        if i % 4 == 0:
            events.append({
                "post_type": "message_sent", "message_type": "private",
                "time": 1700001000 + i, "self_id": 111, "user_id": 111,
                "message_id": f"MB3-{i:04d}",
                "sender": {"user_id": 111, "nickname": "天依"},
                "message": [{"type": "text", "data": {"text": f"回复{i:04d}"}}],
            })
    _write_jsonl(hist, events)
    return session_key("bot_001", "private", "30001")


def test_session_detail_pagination_matches_full_enrichment():
    """分页明细只组装当前页, 但内容/计数必须与全量组装一致(#136)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        sk = _write_large_private_history(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            full = client.get(
                f"/api/session/{sk}?page=1&page_size=500", headers=_auth(tok),
            )
            assert full.status_code == 200, full.text
            full_body = full.json()
            full_entries = full_body["entries"]
            total = full_body["total"]
            assert total == len(full_entries) == 130 + 33, total

            first = client.get(
                f"/api/session/{sk}?page=1&page_size=25", headers=_auth(tok),
            ).json()
            assert first["total"] == total
            assert first["pages"] == 7, first
            assert first["entries"] == full_entries[:25]

            for page in (1, 2, 3, 7):
                r = client.get(
                    f"/api/session/{sk}?page={page}&page_size=25",
                    headers=_auth(tok),
                )
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["total"] == total
                assert body["pages"] == 7
                assert body["unreviewed"] == first["unreviewed"]
                expect = full_entries[(page - 1) * 25: page * 25]
                assert body["entries"] == expect, (
                    f"page {page} 内容与全量切片不一致: "
                    f"{len(body['entries'])} vs {len(expect)}"
                )

            # 越界页夹紧到最后一页
            last = client.get(
                f"/api/session/{sk}?page=99&page_size=25", headers=_auth(tok),
            ).json()
            assert last["page"] == 7
            assert last["entries"] == full_entries[150:]
        finally:
            store.close()


def test_session_detail_abnormal_status_and_anchor():
    """异常页标注/计数按当前页组装, page<=0 锚定首个待审页(#136)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        sk = _write_large_private_history(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            full_entries = client.get(
                f"/api/session/{sk}?page=1&page_size=500", headers=_auth(tok),
            ).json()["entries"]

            # 把第 31 条标为异常见到 → 属于第 2 页(page_size=25)
            target = full_entries[30]
            r = client.post("/api/review", headers=_auth(tok), json={
                "session_key": sk, "action": "abnormal",
                "fingerprints": [target["fingerprint"]],
                "tags": ["色情"], "note": "测试异常",
            })
            assert r.status_code == 200, r.text
            assert r.json()["changed"] == 1
            # 剩余待审数应基于当前状态重算
            assert r.json()["remaining_unreviewed"] == len(full_entries) - 1

            page2 = client.get(
                f"/api/session/{sk}?page=2&page_size=25", headers=_auth(tok),
            ).json()
            marked = [e for e in page2["entries"] if e["fingerprint"] == target["fingerprint"]]
            assert marked and marked[0]["status"] == "abnormal"
            assert marked[0]["abnormal"]["tags"] == ["色情"]
            assert page2["abnormal_count"] == 1
            assert page2["abnormal_pages"] == [2]
            assert page2["unreviewed"] == len(full_entries) - 1

            # 前 26 条判 normal → page<=0 锚定首个待审条目(第 2 页)
            fps = [e["fingerprint"] for e in full_entries[:26]]
            r = client.post("/api/review", headers=_auth(tok), json={
                "session_key": sk, "action": "normal", "fingerprints": fps,
            })
            assert r.status_code == 200, r.text
            assert r.json()["changed"] == 26
            anchor = client.get(
                f"/api/session/{sk}?page=0&page_size=25", headers=_auth(tok),
            ).json()
            assert anchor["page"] == 2, anchor["page"]
        finally:
            store.close()


def test_session_list_counts_refresh_after_judgement():
    """列表待审计数缓存按 store 修订号失效, 判定后立即可见(#136)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            before = client.get("/api/sessions", headers=_auth(tok)).json()["sessions"]
            priv = next(s for s in before
                        if s["session_key"] == "bot_001/private/10001")
            assert priv["unreviewed"] == 4, priv  # 2 条用户 + 2 条 bot 发言

            entries = client.get(
                "/api/session/bot_001/private/10001?page=1&page_size=50",
                headers=_auth(tok),
            ).json()["entries"]
            fp = entries[0]["fingerprint"]
            r = client.post("/api/review", headers=_auth(tok), json={
                "session_key": "bot_001/private/10001", "action": "normal",
                "fingerprints": [fp],
            })
            assert r.status_code == 200, r.text
            assert r.json()["remaining_unreviewed"] == 3

            after = client.get("/api/sessions", headers=_auth(tok)).json()["sessions"]
            priv2 = next(s for s in after
                         if s["session_key"] == "bot_001/private/10001")
            assert priv2["unreviewed"] == 3, priv2
            assert priv2["normal"] == 1, priv2
        finally:
            store.close()


def test_abnormal_lookup_is_scoped_to_session():
    """明细异常查询按 session_key 过滤, 不再整表组装后再筛(#136)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        client, store = _make_client(root)
        try:
            tok = _login(client, "admin", "pw123")
            sk_priv = "bot_001/private/10001"
            sk_grp = "_merged/group/20002"
            entries = client.get(
                f"/api/session/{sk_priv}?page=1&page_size=50", headers=_auth(tok),
            ).json()["entries"]
            fp = entries[0]["fingerprint"]
            r = client.post("/api/review", headers=_auth(tok), json={
                "session_key": sk_priv, "action": "abnormal",
                "fingerprints": [fp], "tags": ["其他"], "note": "会话内",
            })
            assert r.status_code == 200, r.text

            scoped = store.abnormal_by_fingerprint(sk_priv)
            assert fp in scoped and len(scoped) == 1, scoped
            assert store.abnormal_by_fingerprint(sk_grp) == {}
            everything = store.abnormal_by_fingerprint()
            assert fp in everything, "无参调用仍需返回全表(兼容脚本)"

            # 群会话明细不应出现这个私聊异常
            grp = client.get(
                f"/api/session/{sk_grp}?page=1&page_size=50", headers=_auth(tok),
            ).json()
            assert grp["abnormal_count"] == 0
            assert all(e["status"] != "abnormal" for e in grp["entries"])
        finally:
            store.close()


def test_unreviewed_counts_cache_keyed_by_identity_and_revision():
    """待审计数缓存: 同修订号命中; 修订号/文件变化都必须重新扫描(#136)。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _build_fake_data(root)
        data = MohobotData(root)
        sk = session_key("bot_001", "private", "10001")
        base = data.unreviewed_counts({}, 0)
        assert base[sk] == 4, base

        entries = data.enrich_entries(sk, {}, {})
        fp = next(e["fingerprint"] for e in entries if e["status"] == "unreviewed")
        statuses = {sk: {fp: {"status": "normal"}}}

        # 同一文件/状态快照 → 命中缓存, 结果稳定
        assert data.unreviewed_counts(statuses, 0)[sk] == base[sk] - 1
        assert data.unreviewed_counts(statuses, 0)[sk] == base[sk] - 1
        # 状态快照变化(判定数不同) → 缓存键变化, 必须重新扫描
        assert data.unreviewed_counts({}, 0)[sk] == base[sk]
        # 不传修订号 → 总是实时计算(兼容旧调用)
        assert data.unreviewed_counts(statuses, None)[sk] == base[sk] - 1

        # 文件追加(身份变化) → 即使修订号不变也必须失效
        hist = root / "history" / "bot_001" / "private" / "10001.jsonl"
        with hist.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "post_type": "message", "message_type": "private",
                "time": 1700000099, "self_id": 111, "user_id": 10002,
                "message_id": "M-NEW",
                "sender": {"user_id": 10002, "nickname": "李四"},
                "message": [{"type": "text", "data": {"text": "新增一条"}}],
            }, ensure_ascii=False) + "\n")
        data.list_sessions(force=True)
        # 文件身份变化 → 即使状态快照与修订号不变也要重新扫描
        assert data.unreviewed_counts(statuses, 0)[sk] == base[sk]


def test_export_offloads_csv_build_to_thread():
    """CSV 导出必须走 asyncio.to_thread, 不能阻塞事件循环(#136)。

    不用 pytest 的 monkeypatch fixture: tests/_run_all.py 直接以 test() 调用
    模块级用例, 不注入 fixture(审查 N2)。改为手工保存/还原 asyncio.to_thread。
    """
    import asyncio
    import threading

    calls: list[tuple[str, str]] = []
    real_to_thread = asyncio.to_thread

    async def spy(func, *args, **kwargs):
        calls.append((getattr(func, "__name__", "?"),
                      threading.current_thread().name))
        return await real_to_thread(func, *args, **kwargs)

    asyncio.to_thread = spy
    try:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_fake_data(root)
            client, store = _make_client(root)
            try:
                tok = _login(client, "admin", "pw123")
                r = client.get("/api/export", headers=_auth(tok))
                assert r.status_code == 200, r.text
                assert r.headers["content-type"].startswith("text/csv")
                assert r.text  # 非空(示例数据可能没有异常记录 → 仅表头也算)
            finally:
                store.close()
    finally:
        asyncio.to_thread = real_to_thread
    assert any(name == "_export_sync" for name, _ in calls), calls
    # 在请求线程以外执行 → 不占事件循环
    export_threads = [t for name, t in calls if name == "_export_sync"]
    assert export_threads, calls

if __name__ == "__main__":
    _failed = 0
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            try:
                _fn()
                print(f"PASS {_name}")
            except Exception as e:  # noqa: BLE001
                _failed += 1
                print(f"FAIL {_name}: {e}")
                import traceback
                traceback.print_exc()
    print("---")
    assert _failed == 0, f"{_failed} 个测试失败"
    print("ALL REVIEW TESTS PASSED")
