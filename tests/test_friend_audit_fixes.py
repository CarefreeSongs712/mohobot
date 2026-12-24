"""friend-audit 修复验证(随 bugfix/audit-fixes 分支提交).

覆盖:
  X1 分段算法线性化: 与旧实现差分对比(随机+边界) + 400KB 性能回归
  X2 归档失败不再吞掉整条消息派发
  X3 图片归一化上限(前 4 张)
  X4 temperature NaN/字符串防护
运行: .venv/bin/python -m pytest -q tests/test_friend_audit_fixes.py
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _make_handler(data_dir: str):
    from mohobot.message_handler import MessageHandler

    h = MessageHandler.__new__(MessageHandler)
    h._data_dir = data_dir
    h._writer_registry = {}
    h._group_mid_window = {}
    h._group_fp_window = {}
    h._sent_claims = None
    h._history_barrier = None
    h._sync_reply_config(_reply_config())
    return h


def _reply_config():
    from mohobot.models.config import ReplyConfig

    return ReplyConfig()


# ── 旧实现参考版(与修复前 message_handler 逐字等价, 仅换名) ──
_QUOTE_OPEN = "\u201c"
_QUOTE_CLOSE = "\u201d"
_QUOTE_MIN_LEN = 16
_PUNCT_STRONG = "。！？!?…"
_PUNCT_SOFT = "；;，,、"
_SEG_MIN, _SEG_MAX = 12, 60


def _ref_find_long_quote(text):
    open_idx = text.find(_QUOTE_OPEN)
    while open_idx != -1:
        close_idx = text.find(_QUOTE_CLOSE, open_idx + 1)
        if close_idx == -1:
            return ("unclosed", open_idx, -1)
        if close_idx - open_idx - 1 >= _QUOTE_MIN_LEN:
            return ("closed", open_idx, close_idx)
        open_idx = text.find(_QUOTE_CLOSE and _QUOTE_OPEN, close_idx + 1)
    return None


def _ref_quote_prefix_cut(before):
    boundary = "。！？!?…；;，,、：:—\n"
    idx = before.rfind("\n\n")
    if idx != -1:
        return idx + 2
    for i in range(len(before) - 1, -1, -1):
        if before[i] in boundary and before[i] != "\n":
            return i + 1
    return None


def _ref_find_cut(text):
    idx = text.rfind("\n\n")
    if idx != -1 and idx + 2 <= len(text):
        return idx + 2
    for i in range(len(text) - 1, -1, -1):
        if text[i] in _PUNCT_STRONG:
            return i + 1
    for i in range(len(text) - 1, -1, -1):
        if text[i] in _PUNCT_SOFT:
            return i + 1
    return None


def _ref_flush(buffer):
    segments = []
    while True:
        quote = _ref_find_long_quote(buffer)
        if quote is not None:
            kind, open_idx, close_idx = quote
            before = buffer[:open_idx]
            cut = _ref_quote_prefix_cut(before) if before else None
            if kind == "unclosed":
                if cut:
                    segments.append(buffer[:cut])
                    buffer = buffer[cut:]
                break
            if cut is not None and 0 < cut <= open_idx:
                segments.append(buffer[:cut])
                buffer = buffer[cut:]
                continue
            if not before.strip():
                segments.append(buffer[open_idx : close_idx + 1])
                buffer = buffer[close_idx + 1 :]
                continue
            segments.append(buffer[: close_idx + 1])
            buffer = buffer[close_idx + 1 :]
            continue
        idx = buffer.find("\n\n")
        if idx != -1:
            cut = idx + 2
            segments.append(buffer[:cut])
            buffer = buffer[cut:]
            continue
        if len(buffer) >= _SEG_MAX:
            cut = _ref_find_cut(buffer[:_SEG_MAX])
            if cut is None:
                cut = _SEG_MAX
            segments.append(buffer[:cut])
            buffer = buffer[cut:]
            continue
        if len(buffer) >= _SEG_MIN:
            cut = _ref_find_cut(buffer)
            if cut is not None and cut >= _SEG_MIN:
                segments.append(buffer[:cut])
                buffer = buffer[cut:]
                continue
        break
    return {"segments": segments, "rest": buffer}


def test_segmentation_matches_reference_on_random_inputs() -> None:
    """随机+边界输入下, 新实现与旧实现逐段一致。"""
    h = _make_handler(tempfile.mkdtemp(prefix="fa_fix_"))
    rng = random.Random(20261031)
    alphabet = ["好", "，", "a", " ", "“", "”", "\n\n", "词" * 20, "！"]
    texts = ["", "好", "“", "”", "“”", "“" + "词" * 16 + "”", "a" * _SEG_MAX,
             "a" * (_SEG_MAX + 1), "“未闭合" + "词" * 30, "\n\n", "“short”“long……”)"]
    for _ in range(200):
        n = rng.randint(0, 40)
        texts.append("".join(rng.choice(alphabet) for _ in range(n)))
    for i, text in enumerate(texts):
        got = h._flush_ready_segments(text)
        want = _ref_flush(text)
        # Exact differential remains useful where the old algorithm obeys the
        # new contract; changed whitespace-only or over-cap output uses invariants.
        old_blank = any(not segment.strip() for segment in want["segments"])
        old_overlong_segment = False
        for segment in want["segments"]:
            open_at = segment.find(_QUOTE_OPEN)
            close_at = segment.find(_QUOTE_CLOSE, open_at + 1) if open_at >= 0 else -1
            protected_quote = close_at - open_at - 1 >= _QUOTE_MIN_LEN
            if protected_quote:
                old_overlong_segment |= open_at > _SEG_MAX
            else:
                old_overlong_segment |= len(segment) > _SEG_MAX
        old_unclosed_quote = (
            (quote := h._find_long_quote(text)) is not None
            and quote[0] == "unclosed"
        )
        old_long_prefix_over_cap = any(
            (open_at := segment.find(_QUOTE_OPEN)) > _SEG_MAX
            and segment.find(_QUOTE_CLOSE, open_at + 1) - open_at - 1 >= _QUOTE_MIN_LEN
            for segment in want["segments"]
        )
        if not old_blank and not old_overlong_segment and not old_unclosed_quote and not old_long_prefix_over_cap:
            assert got["segments"] == want["segments"], (
                f"case {i} 段列表不一致: {text[:60]!r}\\ngot={got['segments'][:5]}\\nwant={want['segments'][:5]}")
            assert got["rest"] == want["rest"], f"case {i} rest 不一致"
        if old_blank:
            assert not any(not segment.strip() for segment in got["segments"]), (
                f"case {i} 新实现仍返回纯空白段: {got['segments'][:5]}")
        if old_unclosed_quote:
            assert _QUOTE_OPEN in got["rest"], (
                f"case {i} 未闭合引文不应在闭合前发出: {got['segments'][:5]}")
        joined = "".join(got["segments"]) + got["rest"]
        assert (
            "".join(ch for ch in joined if not ch.isspace())
            == "".join(ch for ch in text if not ch.isspace())
        ), f"case {i} 非空白正文丢失/重复: {joined[:60]!r}"
        assert all(segment.strip() for segment in got["segments"]), f"case {i} 出现纯空白段"
        for segment in got["segments"]:
            spans, _ = h._scan_long_quotes(segment)
            if spans:
                assert spans[0][0] <= _SEG_MAX, f"case {i} 引文前缀超过上限: {segment[:80]!r}"
            elif "\n\n" not in segment:
                assert len(segment) <= _SEG_MAX, f"case {i} 非引文段超过上限: {segment[:80]!r}"
    print(f"[X1a] 差分一致: {len(texts)} 组随机+边界输入 OK")


def test_segmentation_large_input_fast() -> None:
    """400KB 引号密集文本应在秒级完成(修复前 65s)。"""
    h = _make_handler(tempfile.mkdtemp(prefix="fa_fix_"))
    text = ("“歌词片段”好啊，" * (400 * 1000 // 9))
    t0 = time.perf_counter()
    out = h._flush_ready_segments(text)
    dt = time.perf_counter() - t0
    assert dt < 2.0, f"400KB 分段耗时 {dt:.1f}s, 仍超线性"
    assert "".join(out["segments"]) + out["rest"] == text
    print(f"[X1b] 400KB 分段 {dt * 1000:.0f}ms(<2s) OK")


async def test_archive_failure_does_not_kill_dispatch() -> None:
    """孤立代理对导致归档编码失败时, 主消息处理必须继续。"""
    import mohobot.message_handler as mh
    from mohobot.models.onebot import Event

    h = _make_handler(tempfile.mkdtemp(prefix="fa_fix_"))
    h._db = None
    h._plugins = None
    h._interceptors = []
    h._ban_interceptor = None
    h._ws = None
    h._global_config = None
    raw = {"post_type": "message", "message_type": "private", "user_id": 4242,
           "message_id": 1, "time": 1760000000,
           "message": [{"type": "text", "data": {"text": "hi \ud83d alone"}}],
           "sender": {"user_id": 4242, "nickname": "x"}}
    ev = Event.from_dict(raw)
    called = {"n": 0}
    orig = mh.MessageHandler._handle_message

    async def spy(self, *a, **k):
        called["n"] += 1

    mh.MessageHandler._handle_message = spy
    try:
        await h.handle_event("bot_001", ev, raw)
    finally:
        mh.MessageHandler._handle_message = orig
    assert called["n"] == 1, "归档失败后主消息处理未执行"
    print("[X2] 归档失败不吞派发 OK")


async def test_image_normalize_capped() -> None:
    """100 个缺 url 图片段最多发起 4 次 get_image。"""
    from mohobot.models.onebot import GroupMessageEvent

    calls = {"n": 0}

    class FakeWS:
        _bot_manager = None

        async def send_to_bot(self, *a, **k):
            calls["n"] += 1
            return {"status": "ok", "retcode": 0, "data": {"base64": "aGVsbG8="}}

    h = _make_handler(tempfile.mkdtemp(prefix="fa_fix_"))
    h._ws = FakeWS()
    imgs = [{"type": "image", "data": {"file": f"{i}.image"}} for i in range(100)]
    ev = GroupMessageEvent(time=1760000000, self_id=1, post_type="message",
                           sub_type="normal", message_id=7, user_id=5, group_id=9,
                           message=imgs, sender={"user_id": 5, "nickname": "u", "card": ""})
    await h._normalize_image_segments("bot_001", ev)
    assert calls["n"] == h._IMAGE_NORMALIZE_MAX == 4, calls["n"]
    print("[X3] 图片归一化上限 4 OK")


def test_temperature_nan_guard() -> None:
    """配置里写 nan/字符串 temperature 时必须回退有限默认值。"""
    import yaml

    from mohobot.models.config import GlobalConfig

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "g.yaml"
        p.write_text(yaml.safe_dump({
            "llm": {"chat_temperature": "nan", "vision_temperature": float("nan"),
                    "emotion_temperature": "abc"},
        }), encoding="utf-8")
        cfg = GlobalConfig.load(str(p))
    assert cfg.llm.chat_temperature == 0.7, cfg.llm.chat_temperature
    assert cfg.llm.vision_temperature == 0.3, cfg.llm.vision_temperature
    assert cfg.llm.emotion_temperature == 0.3, cfg.llm.emotion_temperature
    # 合法值不受影响
    with tempfile.TemporaryDirectory() as td2:
        p2 = Path(td2) / "g.yaml"
        p2.write_text(yaml.safe_dump({"llm": {"chat_temperature": 1.25}}), encoding="utf-8")
        cfg2 = GlobalConfig.load(str(p2))
        assert abs(cfg2.llm.chat_temperature - 1.25) < 1e-9
    print("[X4] temperature NaN/字符串防护 OK")


# ── 第二批: WS token / to_thread / 括号嵌套 / 缓存观测配套测试 ──

def test_ws_token_ok_matrix() -> None:
    """OneBot v11 access_token: Bearer 头 / 查询参数 / 空配置放行。"""
    from mohobot.ws_server import WSServer

    ok = WSServer._token_ok
    # 未配置 → 放行(兼容旧部署)
    assert ok("", {}, "/ws") is True
    assert ok("", {"authorization": "Bearer whatever"}, "/ws") is True
    # Bearer 头
    assert ok("s3cret", {"authorization": "Bearer s3cret"}, "/ws") is True
    assert ok("s3cret", {"Authorization": "Bearer s3cret"}, "/ws") is True
    assert ok("s3cret", {"authorization": "Bearer wrong"}, "/ws") is False
    assert ok("s3cret", {"authorization": "s3cret"}, "/ws") is False, "非 Bearer 前缀不接受"
    # 查询参数(OneBot v11 标准备选)
    assert ok("s3cret", {}, "/ws?access_token=s3cret") is True
    assert ok("s3cret", {}, "/ws?access_token=wrong&x=1") is False
    assert ok("s3cret", {}, "/ws") is False
    print("[Y1] WS token 矩阵 OK")


async def test_persist_legacy_turn_off_event_loop() -> None:
    """_persist_legacy_turn 走 to_thread: 两行 conversation 落库且不阻塞。"""
    import sqlite3

    from mohobot.db.database_manager import DatabaseManager

    with tempfile.TemporaryDirectory() as td:
        db = DatabaseManager(db_folder=td, db_file="t.db")
        h = _make_handler(td)
        h._db = db
        from mohobot.models.onebot import Event
        ev = Event.from_dict({
            "post_type": "message", "message_type": "private", "user_id": 4242,
            "message_id": 5, "time": 1760000000,
            "message": [{"type": "text", "data": {"text": "hi"}}],
            "sender": {"user_id": 4242, "nickname": "x"}})
        await h._persist_legacy_turn("bot_001", "private", "4242", ev, "hi", "回复")
        con = sqlite3.connect(Path(td) / "t.db")
        try:
            n = con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            sources = [r[0] for r in con.execute("SELECT source FROM conversations").fetchall()]
        finally:
            con.close()
        assert n == 2, n
        assert sorted(sources) == ["agent", "user"], sources
    print("[Y2] persist 轮次 2 行落库(经 to_thread) OK")


def test_schedule_nested_bracket_no_leak() -> None:
    """内层同型括号不再把残留文本漏进正文。"""
    from plugins.proactive_chat.proactive_chat_core.engine import ProactiveEngine

    eng = ProactiveEngine.__new__(ProactiveEngine)
    raws, body = eng._extract_schedule("[SCHEDULE: [x] 2026-10-31 18:00（明天）] 你好呀")
    assert body.strip() == "你好呀", f"正文残留: {body!r}"
    assert len(raws) == 1 and "2026-10-31" in raws[0]
    # 常规用例不受影响
    raws2, body2 = eng._extract_schedule("[SCHEDULE: 2026-10-31 18:00] 先发正文")
    assert body2.strip() == "先发正文"
    assert eng._parse_schedule_time(raws2[0]) is not None
    print("[Y3] 括号深度配对 OK")


def test_quote_cache_instance_isolated() -> None:
    """_quote_cache 为实例属性, 多 handler 不共享。"""
    from mohobot.message_handler import MessageHandler

    h1 = MessageHandler(ws_server=None, context_manager=None, llm_service=None,
                        plugin_system=None, data_dir=tempfile.mkdtemp(prefix="fa_q1_"))
    h2 = MessageHandler(ws_server=None, context_manager=None, llm_service=None,
                        plugin_system=None, data_dir=tempfile.mkdtemp(prefix="fa_q2_"))
    h1._quote_cache["k"] = (time.time() + 60, "v")
    assert "k" not in h2._quote_cache
    print("[Y4] quote cache 实例隔离 OK")


async def test_archive_echo_timeout_falls_back_to_local_id() -> None:
    """echo 超时(8s 兜底)后仍以 local: id 归档, 不丢 bot 发言。"""
    from mohobot.bot_manager import BotManager
    from mohobot.ws_server import WSServer

    with tempfile.TemporaryDirectory() as td:
        ws = WSServer(bot_manager=BotManager(data_dir=td), data_dir=td)
        ws._ARCHIVE_ECHO_TIMEOUT = 0.05  # 实例级覆盖, 测试不必等 8s
        fut = asyncio.get_running_loop().create_future()  # 永不 resolve
        t0 = time.perf_counter()
        await ws._archive_sent_message(
            "bot_001", "group", 42, "send_group_msg",
            {"message": [{"type": "text", "data": {"text": "hi"}}]},
            fut, "echo-test", "auto", owns_response=True)
        dt = time.perf_counter() - t0
        assert dt < 2.0, f"超时兜底耗时 {dt:.1f}s"
        f = Path(td) / "history/group/42.jsonl"
        assert f.exists(), "超时后应兜底归档"
        line = json.loads(f.read_text(encoding="utf-8").splitlines()[0])
        assert line["post_type"] == "message_sent"
        assert str(line["message_id"]).startswith("local:"), line["message_id"]
    print("[Y5] echo 超时 local: 兜底归档 OK")


def test_old_prefix_len_guard() -> None:
    """孤立 summary 前缀不再反复压缩; 有旧非 summary 内容才返回非 0。"""
    from mohobot.context_manager import ContextManager

    cm = ContextManager(data_dir=tempfile.mkdtemp(prefix="fa_m12_"))
    now = time.time()
    old = now - 10 * 3600
    summary = {"role": "summary", "content": "s", "timestamp": old}
    # 全是 summary → 0(防孤立总结块反复再总结)
    assert cm._old_prefix_len([summary, dict(summary)]) == 0
    # 前导 summary + 旧非 summary → 非零且计入
    entries = [summary, {"role": "u", "content": "a", "timestamp": old}]
    assert cm._old_prefix_len(entries) == 2
    # 近期消息 → 0
    recent = {"role": "u", "content": "a", "timestamp": now - 60}
    assert cm._old_prefix_len([recent]) == 0
    print("[Y6] 孤立 summary 守卫 OK")


def test_review_login_constant_delay() -> None:
    """review 面板登录同样有 0.5s 恒定延迟(与主面板同款防爆破)。"""
    import time as _t

    from fastapi.testclient import TestClient
    from review.config import ReviewConfig, ReviewUser
    from review.hash_password import hash_password
    from review.loader import MohobotData
    from review.app import create_app
    from review.store import ReviewStore

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        h = hash_password("pw123")
        cfg = ReviewConfig(users=[ReviewUser("admin", h)])
        data = MohobotData(root)
        store = ReviewStore(root / "review.db")
        app = create_app(cfg, data, store, config_path=root / "config.yaml")
        client = TestClient(app)
        t0 = _t.monotonic()
        r = client.post("/api/login", json={"username": "admin", "password": "wrong"})
        dt = _t.monotonic() - t0
        assert r.status_code == 401
        assert dt >= 0.45, f"review 登录耗时 {dt:.2f}s, 未达 0.5s 硬延迟"
    print("[Y7] review 登录 0.5s 硬延迟 OK")


async def test_plugin_config_update_callback_invoked() -> None:
    """on_config_update(同步)必须被调用——变异 M33 的缺口回归。"""
    from mohobot.interceptors.plugin_system import PluginSystem

    with tempfile.TemporaryDirectory() as td:
        plug = Path(td) / "dummyplug"
        plug.mkdir()
        (plug / "main.py").write_text(
            "class Plugin:\n"
            "    _calls = []\n"
            "    def on_config_update(self, config):\n"
            "        type(self)._calls.append(dict(config))\n",
            encoding="utf-8")
        (plug / "_conf_schema.json").write_text(
            '{"foo": {"type": "int", "default": 0}}', encoding="utf-8")
        ps = PluginSystem(plugins_dir=str(td), data_dir=str(Path(td) / "data"))
        await ps.load_plugins()
        assert await ps.save_plugin_config("dummyplug", {"foo": 5})
        meta = next(m for m in ps._plugins if m["name"] == "dummyplug")
        calls = meta["instance"].__class__._calls
        assert calls and calls[-1].get("foo") == 5, calls
    print("[Y8] on_config_update 同步回调被调用 OK")


# ── C-2 稳定 system 前缀布局(实验开关) ────────────────────────

def _layout_svc(stable: bool):
    from mohobot.llm_service import LLMService
    from mohobot.models.config import GlobalConfig

    svc = LLMService.__new__(LLMService)
    svc._cfg = GlobalConfig()
    svc._cfg.llm.stable_system_prefix = stable
    svc._song_annotator = None
    svc._news_annotator = None
    return svc


def _layout_event(user_id: int, ts: int):
    from mohobot.models.onebot import Event

    return Event.from_dict({
        "post_type": "message", "message_type": "group", "group_id": 42,
        "user_id": user_id, "message_id": 1000 + user_id, "time": ts,
        "message": [{"type": "text", "data": {"text": "你好"}}],
        "sender": {"user_id": user_id, "nickname": f"u{user_id}", "card": f"卡{user_id}"},
    })


_LAYOUT_CTX = [
    {"role": "777-测试", "content": "早", "timestamp": 1760000001},
    {"role": "assistant", "content": "早呀", "timestamp": 1760000002},
    {"role": "system", "content": "【群聊最近消息】\n10:00 u777: 早"},
    {"role": "perception", "content": "【感知】今天是工作日"},
    {"role": "emotion", "content": "【情感】好感 10"},
]


async def test_layout_stable_prefix() -> None:
    from types import SimpleNamespace

    svc = _layout_svc(True)
    bot_cfg = SimpleNamespace(nickname="测试bot", tts_enabled=False)
    m1 = await svc._prepare_messages("bot_001", _layout_event(777, 1760000000),
                                     _LAYOUT_CTX, bot_cfg)
    # [0] 稳定: 不含任何易变块标记
    head = m1[0]["content"]
    for marker in ("【服务端当前时间", "【环境感知】", "当前对话环境", "【情感】"):
        assert marker not in head, f"messages[0] 含易变块: {marker}"
    # 尾部 system 携带全部易变块, 且位于最终 user 之前
    sys_idx = [i for i, m in enumerate(m1) if m["role"] == "system"]
    tail = m1[sys_idx[-1]]["content"]
    for marker in ("当前对话环境", "【服务端辅助信息使用规则】", "【环境感知】",
                   "【服务端当前时间"):
        assert marker in tail, f"尾部 system 缺 {marker}"
    assert "【情感】好感 10" in tail
    assert m1[-1]["role"] == "user"
    assert sys_idx[-1] == len(m1) - 2
    # 稳定性: 不同发送者/时间的两次构建, [0] 与整个历史前缀逐字节一致
    m2 = await svc._prepare_messages("bot_001", _layout_event(888, 1760000900),
                                     _LAYOUT_CTX, bot_cfg)
    assert m1[0]["content"] == m2[0]["content"], "messages[0] 不稳定"
    pre1 = [m["content"] for m in m1[: sys_idx[-1]]]
    pre2 = [m["content"] for m in m2[: sys_idx[-1]]]
    assert pre1 == pre2, "稳定前缀(至尾部 system 之前)不一致"
    # 使用规则导语随块携带(防"评论服务端信息"回归)
    assert "不是用户消息" in tail
    print("[Z1] 稳定前缀布局 OK([0] 逐字节稳定, 易变块在尾部 system)")


async def test_layout_legacy_mode_unchanged() -> None:
    from types import SimpleNamespace

    svc = _layout_svc(False)
    bot_cfg = SimpleNamespace(nickname="测试bot", tts_enabled=False)
    m = await svc._prepare_messages("bot_001", _layout_event(777, 1760000000),
                                    _LAYOUT_CTX, bot_cfg)
    # 旧行为: 易变块全部在 messages[0]
    for marker in ("当前对话环境", "【服务端辅助信息使用规则】", "【环境感知】",
                   "【服务端当前时间"):
        assert marker in m[0]["content"], f"旧布局缺 {marker}"
    assert m[-1]["role"] == "user"
    print("[Z2] 旧布局(默认关闭)行为不变 OK")


def test_stable_prefix_config_roundtrip() -> None:
    import yaml

    from mohobot.models.config import GlobalConfig

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "g.yaml"
        p.write_text(yaml.safe_dump({"llm": {"stable_system_prefix": True}}),
                     encoding="utf-8")
        cfg = GlobalConfig.load(str(p))
        assert cfg.llm.stable_system_prefix is True
        d = cfg.to_dict()["llm"]
        assert d["stable_system_prefix"] is True
    # 默认关闭
    assert GlobalConfig().llm.stable_system_prefix is False
    print("[Z3] stable_system_prefix 配置 roundtrip + 默认关闭 OK")


# ── issue #103: WS token 调用点回归 + 用量窗口月初越界 ─────────

class _FakeWSConn:
    """够 _handle_connection 用的最小 websocket 桩。"""

    def __init__(self, headers, path="/ws"):
        from types import SimpleNamespace
        self.request = SimpleNamespace(headers=headers, path=path)
        self.remote_address = ("1.2.3.4", 11111)
        self.closed = None

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


def _ws_server_with_token(token: str, td: str):
    from mohobot.bot_manager import BotManager
    from mohobot.ws_server import WSServer

    bm = BotManager(data_dir=td)
    ws = WSServer(bot_manager=bm, data_dir=td)
    ws._access_token = token
    calls = []
    orig = bm.register

    def spy_register(qq, websocket):
        calls.append(str(qq))
        return orig(qq, websocket)

    bm.register = spy_register
    return ws, calls


async def test_ws_connection_auth_end_to_end() -> None:
    """回归 issue #103 P1: 走 _handle_connection 的鉴权调用点
    (此前只测了 _token_ok 方法本身, 调用点少传 configured 的 TypeError 没抓到)。"""
    hdr = {"x-self-id": "4242", "x-client-role": "Universal"}
    # 1) 正确 Bearer → 注册
    with tempfile.TemporaryDirectory() as td:
        ws, calls = _ws_server_with_token("s3cret", td)
        conn = _FakeWSConn({**hdr, "authorization": "Bearer s3cret"})
        await ws._handle_connection(conn)
        assert calls == ["4242"], calls
        assert conn.closed is None
    # 2) 错误 token → 1008 拒绝且不注册
    with tempfile.TemporaryDirectory() as td:
        ws, calls = _ws_server_with_token("s3cret", td)
        conn = _FakeWSConn({**hdr, "authorization": "Bearer wrong"})
        await ws._handle_connection(conn)
        assert calls == []
        assert conn.closed == (1008, "invalid access token")
    # 3) 查询参数 → 放行
    with tempfile.TemporaryDirectory() as td:
        ws, calls = _ws_server_with_token("s3cret", td)
        conn = _FakeWSConn(hdr, "/ws?access_token=s3cret")
        await ws._handle_connection(conn)
        assert calls == ["4242"] and conn.closed is None
    # 4) 配置了 token 但未提供 → 拒绝
    with tempfile.TemporaryDirectory() as td:
        ws, calls = _ws_server_with_token("s3cret", td)
        conn = _FakeWSConn(hdr)
        await ws._handle_connection(conn)
        assert calls == [] and conn.closed[0] == 1008
    # 5) 未配置 token(默认空) → 不校验直接放行
    with tempfile.TemporaryDirectory() as td:
        ws, calls = _ws_server_with_token("", td)
        conn = _FakeWSConn({**hdr, "authorization": "Bearer whatever"})
        await ws._handle_connection(conn)
        assert calls == ["4242"]
    print("[Y9] WS 连接鉴权端到端(调用点回归) OK")


def test_usage_window_month_boundary() -> None:
    """回归 issue #103 P2: /用量 7d 在每月 1~6 日不得抛 ValueError。"""
    from datetime import datetime

    from mohobot.utils.time_utils import TZ_UTC8
    from plugins.usage_stats.main import Plugin

    now = datetime(2026, 11, 1, 15, 0, tzinfo=TZ_UTC8)  # 月初(触发日)
    expect = datetime(2026, 10, 26, 0, 0, tzinfo=TZ_UTC8).timestamp()
    assert Plugin._since_ts(now, 7) == expect
    assert Plugin._since_ts(now, 1) == datetime(2026, 11, 1, 0, 0, tzinfo=TZ_UTC8).timestamp()
    now2 = datetime(2026, 10, 31, 9, 0, tzinfo=TZ_UTC8)  # 月末
    assert Plugin._since_ts(now2, 7) == datetime(2026, 10, 25, 0, 0, tzinfo=TZ_UTC8).timestamp()
    print("[Y10] 用量窗口月初/跨月 OK")


async def test_usage_command_window_frozen_clock() -> None:
    """P3-1 加固(审查发现): 冻结时钟走 /用量 7d 命令路径, 断言
    _load_records 收到的窗口起点 == _since_ts(冻结now, 7)。
    冻结在月初, 调用点若回退成 now.day - 6 会当场 ValueError——
    任何一天都能杀掉该变异(此前只有每月 1~6 日 CI 才能抓到)。"""
    import datetime as dtmod
    from datetime import datetime

    from mohobot.models.onebot import Event
    from mohobot.utils.time_utils import TZ_UTC8
    from plugins.usage_stats.main import Plugin

    frozen = datetime(2026, 11, 1, 13, 0, tzinfo=TZ_UTC8)

    class FrozenDT(dtmod.datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen.astimezone(tz) if tz else frozen.replace(tzinfo=None)

    orig = dtmod.datetime
    dtmod.datetime = FrozenDT
    try:
        plug = Plugin()
        plug._admin_ids = ["4242"]
        captured = {}

        def fake_load(since_ts):
            captured["since"] = since_ts
            return []

        plug._load_records = fake_load
        ev = Event.from_dict({
            "post_type": "message", "message_type": "private", "user_id": 4242,
            "message_id": 9, "time": 1762000000,
            "message": [{"type": "text", "data": {"text": "/用量 7d"}}],
            "sender": {"user_id": 4242, "nickname": "x"}})
        handled, reply = await plug.on_message("bot_001", ev, {})
        assert handled is True
        expect = frozen.replace(hour=0, minute=0, second=0, microsecond=0)
        expect = (expect - dtmod.timedelta(days=6)).timestamp()
        assert captured["since"] == expect, captured["since"]
        assert "没有用量记录" in (reply or "")
    finally:
        dtmod.datetime = orig
    print("[Y11] /用量 7d 命令路径冻结时钟回归 OK")
