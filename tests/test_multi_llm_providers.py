"""多提供商(providers)回归: 每套 base_url + api_key 并存 + 按 bot 路由。

场景: 同时配置 snowluma 与 deepseek 两套 key, 全局默认走 snowluma,
某个 bot 用 chat_provider_override 走 deepseek; 未配置 providers 时回退旧字段。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from openai import APIStatusError
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.models.config import (  # noqa: E402
    BotConfig,
    GlobalConfig,
    LLMConfig,
    _normalize_llm_fallback,
    _normalize_llm_fallback_scenarios,
    _normalize_providers,
)


def _llm_with_providers() -> LLMConfig:
    llm = LLMConfig()
    llm.providers = _normalize_providers([
        {
            "id": "snowluma", "name": "SnowLuma",
            "base_url": "https://api.snowluma.example/v1",
            "api_key": "sk-snow", "default_model": "gpt-4o",
            "models": ["gpt-4o", "claude-sonnet-4"],
        },
        {
            "id": "deepseek", "name": "DeepSeek",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-deep", "default_model": "deepseek-chat",
            "models": ["deepseek-chat", "vision-x", "emotion-y"],
        },
    ])
    llm.chat_provider = "snowluma"
    llm.chat_model = "global-model"
    return llm


# ── 1. 配置层 ────────────────────────────────────────────────

def test_normalize_providers_filters_invalid():
    out = _normalize_providers([
        {"id": "a", "name": "A", "models": "m1, m2"},
        {"id": "a", "name": "dup"},          # 重复 id 丢弃
        {"name": "no-id"},                   # 无 id 丢弃
        "not-a-dict",                        # 非 dict 丢弃
        {"id": "b", "models": ["x", " ", "y"]},
    ])
    assert [p["id"] for p in out] == ["a", "b"]
    assert out[0]["models"] == ["m1", "m2"]
    assert out[1]["models"] == ["x", "y"]
    # 非法输入不炸
    assert _normalize_providers(None) == []
    assert _normalize_providers("bad") == []


def test_fallback_config_normalization_preserves_false_and_zero():
    disabled = _normalize_llm_fallback({"enabled": False, "cooldown_seconds": 0})
    assert disabled.enabled is False and disabled.cooldown_seconds == 0
    malformed = _normalize_llm_fallback({"enabled": "false", "cooldown_seconds": -1})
    assert malformed.enabled is True and malformed.cooldown_seconds == 90
    assert _normalize_llm_fallback({"enabled": True, "cooldown_seconds": 86401}).cooldown_seconds == 90
    assert _normalize_llm_fallback(None).cooldown_seconds == 90


def test_inactive_fallback_scenarios_drop_hidden_targets():
    """Issue #255: inherit/primary_only must not keep stale hidden targets.

    Legacy configs carrying such residue must be normalized away on load and
    must no longer be validated or block provider/model edits.
    """
    scenarios = _normalize_llm_fallback_scenarios({
        "chat": {"mode": "inherit", "targets": [{"provider": "gone", "model": "m"}]},
        "vision": {"mode": "primary_only", "targets": [{"provider": "deep", "model": "vision-v1"}]},
        "emotion": {"mode": "custom", "targets": [{"provider": "deep", "model": "emotion-y"}]},
    })
    assert scenarios["chat"] == {"mode": "inherit", "targets": []}
    assert scenarios["vision"] == {"mode": "primary_only", "targets": []}
    assert scenarios["emotion"] == {"mode": "custom", "targets": [{"provider": "deep", "model": "emotion-y"}]}


def test_provider_config_roundtrip():
    cfg = GlobalConfig()
    cfg.llm = _llm_with_providers()
    cfg.llm.fallback.scenarios = {
        "chat": {"mode": "custom", "targets": [{"provider": "deepseek", "model": ""}]},
        "vision": {"mode": "primary_only", "targets": []},
    }
    cfg.llm.vision_provider = "deepseek"
    cfg.llm.fallback.enabled = False
    cfg.llm.fallback.cooldown_seconds = 0
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "config.yaml"
        cfg.save(path)
        loaded = GlobalConfig.load(path)
        ids = [p["id"] for p in loaded.llm.providers]
        assert ids == ["snowluma", "deepseek"], ids
        assert loaded.llm.chat_provider == "snowluma"
        assert loaded.llm.vision_provider == "deepseek"
        assert loaded.llm.providers[0]["api_key"] == "sk-snow"
        assert loaded.llm.fallback.enabled is False
        assert loaded.llm.fallback.cooldown_seconds == 0
        assert loaded.llm.fallback.scenarios["chat"]["targets"][0]["provider"] == "deepseek"
        # to_dict 也要带上(WebUI 依赖)
        d = cfg.to_dict()["llm"]
        assert len(d["providers"]) == 2 and d["chat_provider"] == "snowluma"
        assert d["fallback"] == {
            "enabled": False,
            "cooldown_seconds": 0,
            "scenarios": {
                "chat": {"mode": "custom", "targets": [{"provider": "deepseek", "model": ""}]},
                "vision": {"mode": "primary_only", "targets": []},
            },
        }


def test_bot_provider_override_roundtrip():
    bot = BotConfig.load(Path("/nonexistent")) if False else BotConfig()
    bot.bot_id = "bot_001"
    bot.chat_provider_override = "deepseek"
    bot.vision_provider_override = "snowluma"
    data = bot.to_dict()
    assert data["chat_provider_override"] == "deepseek"
    assert data["vision_provider_override"] == "snowluma"


# ── 2. LLMService 解析层 ────────────────────────────────────

def _service(llm: LLMConfig):
    from mohobot.llm_service import LLMService

    svc = object.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = {
        "snowluma": SimpleNamespace(name="snow-client"),
        "deepseek": SimpleNamespace(name="deep-client"),
    }
    svc._chat_client = SimpleNamespace(name="legacy-chat")
    svc._vision_client = SimpleNamespace(name="legacy-vision")
    svc._emotion_client = None
    svc._available = True
    svc._vision_available = True
    return svc


def test_specs_normalized_with_fallbacks():
    from mohobot.llm_service import LLMService

    llm = _llm_with_providers()
    specs = LLMService._provider_specs(llm)
    assert set(specs) == {"snowluma", "deepseek"}
    assert specs["snowluma"]["base_url"] == "https://api.snowluma.example/v1"
    assert specs["snowluma"]["default_model"] == "gpt-4o"
    # 缺 api_key 的项不进入(无法建 client)
    llm2 = LLMConfig()
    llm2.providers = [{"id": "x", "base_url": "https://x", "api_key": ""}]
    assert LLMService._provider_specs(llm2) == {}


def test_provider_without_base_url_inherits_global():
    """只填 api_key 的 provider 复用 chat_base_url(同端点换 key 的常见用法)。

    对抗验证时发现文档写成"两者都必须有", 与实现(回退)不符; 这里用测试锁住
    真实语义, 避免后续被误改。
    """
    llm = LLMConfig(chat_base_url="https://global.example/v1", chat_api_key="sk-global")
    llm.providers = _normalize_providers([
        {"id": "keyonly", "api_key": "sk-alt", "default_model": "m-alt"},
    ])
    specs = None
    from mohobot.llm_service import LLMService

    specs = LLMService._provider_specs(llm)
    assert "keyonly" in specs, specs
    assert specs["keyonly"]["base_url"] == "https://global.example/v1"
    assert specs["keyonly"]["api_key"] == "sk-alt"

    # 既没有 key 也没有地址 → 排除
    llm2 = LLMConfig(chat_api_key="")
    llm2.providers = _normalize_providers([{"id": "empty"}])
    assert LLMService._provider_specs(llm2) == {}


def test_chat_target_uses_global_provider():
    svc = _service(_llm_with_providers())
    client, model, pid = svc._resolve_chat_target(None)
    assert pid == "snowluma"
    assert client.name == "snow-client"
    assert model == "gpt-4o", "应使用提供商 default_model"


def test_chat_target_bot_override():
    svc = _service(_llm_with_providers())
    bot = BotConfig(bot_id="bot_002", chat_provider_override="deepseek")
    client, model, pid = svc._resolve_chat_target(bot)
    assert pid == "deepseek"
    assert client.name == "deep-client"
    assert model == "deepseek-chat"


def test_chat_target_bot_model_override_wins():
    svc = _service(_llm_with_providers())
    bot = BotConfig(
        bot_id="bot_003", chat_provider_override="deepseek",
        chat_model_override="deepseek-reasoner",
    )
    _, model, pid = svc._resolve_chat_target(bot)
    assert pid == "deepseek"
    assert model == "deepseek-reasoner"


def test_chat_target_falls_back_to_legacy_when_no_provider():
    llm = LLMConfig(chat_model="legacy-model")
    svc = _service(llm)
    client, model, pid = svc._resolve_chat_target(None)
    assert pid == "" and client.name == "legacy-chat"
    assert model == "legacy-model"


def test_chat_target_unknown_provider_falls_back():
    llm = _llm_with_providers()
    llm.chat_provider = "not-exist"
    svc = _service(llm)
    client, model, pid = svc._resolve_chat_target(None)
    assert pid == "" and client.name == "legacy-chat"
    assert model == "global-model"


def test_custom_vision_targets_require_registered_explicit_models():
    from mohobot.llm_service import _ChatTarget

    llm = _llm_with_providers()
    llm.fallback.scenarios = {
        "vision": {"mode": "custom", "targets": [
            {"provider": "deepseek", "model": "vision-x"},
            {"provider": "snowluma", "model": ""},
            {"provider": "deepseek", "model": "not-registered"},
        ]},
    }
    svc = _service(llm)
    primary = _ChatTarget(svc._provider_clients["snowluma"], "vision-primary", "snowluma", ("sk-snow", "https://api.snowluma.example/v1"))
    targets = svc._fallback_targets(
        primary, "vision", llm, svc._provider_clients, True,
    )
    assert [(target.provider_id, target.model) for target in targets] == [
        ("snowluma", "vision-primary"), ("deepseek", "vision-x"),
    ]


def test_vision_target_uses_provider_default_model():
    llm = _llm_with_providers()
    llm.vision_provider = "deepseek"
    llm.vision_model = "global-vision"
    svc = _service(llm)
    client, model, pid = svc._resolve_vision_target(None)
    assert pid == "deepseek" and client.name == "deep-client"
    assert model == "deepseek-chat"  # provider default_model

    # bot 覆盖 vision 模型 > provider 默认
    bot = BotConfig(bot_id="b", vision_model_override="vision-x")
    _, model2, _ = svc._resolve_vision_target(bot)
    assert model2 == "vision-x"


# ── 3. 可用性判定 ───────────────────────────────────────────

def test_install_clients_marks_available_with_only_providers():
    """只有 providers(无旧 chat_api_key)时也应视为 LLM 可用。"""
    from mohobot.llm_service import LLMService

    llm = _llm_with_providers()
    svc = object.__new__(LLMService)
    svc._provider_clients = {}
    svc._client_identities = {}
    LLMService._install_clients(
        svc, llm,
        {"chat": None, "vision": None, "emotion": None},
        {"chat": None, "vision": None, "emotion": None},
        {"snowluma": SimpleNamespace(name="c1")},
    )
    assert svc._available is True, "多提供商存在时不应判定为不可用"


def test_install_clients_vision_available_via_provider():
    from mohobot.llm_service import LLMService

    llm = _llm_with_providers()
    llm.vision_provider = "deepseek"
    svc = object.__new__(LLMService)
    LLMService._install_clients(
        svc, llm,
        {"chat": None, "vision": None, "emotion": None},
        {"chat": None, "vision": None, "emotion": None},
        {"deepseek": SimpleNamespace(name="c2")},
    )
    assert svc._vision_available is True


# ── 4. WebUI API 层(掩码回填) ───────────────────────────────

def test_providers_api_masks_keys_and_keeps_original():
    from fastapi.testclient import TestClient

    from mohobot.web_panel.app import WebPanel

    def _pwd_hash(password: str) -> str:
        import hashlib
        import secrets

        salt = secrets.token_hex(16)
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()
        return f"pbkdf2_sha256${salt}${h}"

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg = GlobalConfig()
        cfg.data_dir = str(tmp / "data")
        cfg.llm = _llm_with_providers()
        cfg_path = tmp / "global.yaml"
        cfg.save(cfg_path)

        panel = WebPanel(
            host="127.0.0.1", port=0, username="admin",
            password_hash=_pwd_hash("pw"),
            data_dir=str(tmp / "data"), config_path=str(cfg_path),
        )
        client = TestClient(panel._app)
        r = client.post("/api/login", json={"username": "admin", "password": "pw"})
        auth = {"Authorization": "Bearer " + r.json()["token"]}

        # GET: Key 应被掩码
        r = client.get("/api/providers", headers=auth)
        assert r.status_code == 200, r.text
        items = r.json()["providers"]
        assert [p["id"] for p in items] == ["snowluma", "deepseek"]
        assert "sk-snow" not in r.text, "API Key 不得明文返回"

        # PUT: 只改 name/base_url, api_key 留空 → 保留原 key
        data = {
            "providers": [
                {"id": "snowluma", "name": "SnowLuma-改", "base_url": "https://new.example/v1",
                 "api_key": ""},
                {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com",
                 "api_key": ""},
            ],
            "chat_provider": "deepseek",
            "vision_provider": "",
            "emotion_provider": "",
        }
        r = client.put("/api/providers", headers=auth, json={"data": data})
        assert r.status_code == 200, r.text

        reloaded = GlobalConfig.load(cfg_path)
        by_id = {p["id"]: p for p in reloaded.llm.providers}
        assert by_id["snowluma"]["name"] == "SnowLuma-改"
        assert by_id["snowluma"]["api_key"] == "sk-snow", "留空应保留原 Key"
        assert reloaded.llm.chat_provider == "deepseek"


# ── 5. fallback policy and stream boundaries ─────────────────


def _status_error(status: int) -> APIStatusError:
    response = httpx.Response(
        status, request=httpx.Request("POST", "https://provider.example/v1/chat/completions")
    )
    return APIStatusError(f"upstream {status}", response=response, body=None)


async def test_transient_failure_falls_back_and_cools_primary():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    primary = _ChatTarget(SimpleNamespace(), "m1", "p1", ("k1", "u1"))
    backup = _ChatTarget(SimpleNamespace(), "m2", "p2", ("k2", "u2"))
    calls = []

    async def operation(target):
        calls.append(target.provider_id)
        if target.provider_id == "p1":
            raise _status_error(503)
        return "ok"

    result, target, error = await svc._request_with_fallback(
        [primary, backup], operation, True, 90,
    )
    assert (result, target.provider_id, error) == ("ok", "p2", None)
    assert calls == ["p1", "p2"]
    assert svc._fallback_cooldown_key(primary) in svc._fallback_cooldowns
    assert "k1" not in repr(svc._fallback_cooldowns)


async def test_custom_fallback_budget_bounds_attempts():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    targets = [
        _ChatTarget(SimpleNamespace(), f"m{index}", f"p{index}", (f"k{index}", f"u{index}"))
        for index in range(3)
    ]
    calls = []

    async def operation(target):
        calls.append(target.provider_id)
        await asyncio.sleep(1)
        return "ok"

    started = asyncio.get_running_loop().time()
    result, target, error = await svc._request_with_fallback(
        targets, operation, True, 0, budget_seconds=0.03,
    )
    elapsed = asyncio.get_running_loop().time() - started
    assert result is None and error is not None
    assert calls
    assert calls == [f"p{index}" for index in range(len(calls))]
    assert target.provider_id == calls[-1]
    assert len(calls) <= len(targets)
    assert elapsed < 0.3


async def test_custom_fallback_attempt_order_without_wall_clock_dependency():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    targets = [
        _ChatTarget(SimpleNamespace(), f"m{index}", f"p{index}", (f"k{index}", f"u{index}"))
        for index in range(3)
    ]
    calls = []

    async def operation(target):
        calls.append(target.provider_id)
        raise _status_error(503)

    result, target, error = await svc._request_with_fallback(
        targets, operation, True, 0, budget_seconds=0.3,
    )

    assert result is None and error is not None
    assert calls == ["p0", "p1", "p2"]
    assert target.provider_id == "p2"


async def test_emotion_single_target_transient_failure_enters_shared_cooldown():
    from mohobot.llm_service import LLMService

    class FailingCompletions:
        async def create(self, **kwargs):
            raise _status_error(503)

    llm = _llm_with_providers()
    llm.emotion_provider = "deepseek"
    llm.emotion_model = "emotion-y"
    llm.fallback.enabled = True
    llm.fallback.cooldown_seconds = 90
    llm.fallback.scenarios = {
        "emotion": {"mode": "primary_only", "targets": []},
    }

    svc = object.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = {
        "deepseek": SimpleNamespace(
            chat=SimpleNamespace(completions=FailingCompletions()),
        ),
    }
    svc._client_identities = {}
    svc._emotion_client = None
    svc._fallback_cooldowns = {}

    result = await svc.analyze_emotion("test")

    assert result is None
    assert len(svc._fallback_cooldowns) == 1
    cooldown_key = next(iter(svc._fallback_cooldowns))
    assert cooldown_key[0] == "deepseek"
    assert cooldown_key[1] == "emotion-y"


async def test_emotion_single_target_does_not_cool_when_fallback_disabled_or_zero():
    from mohobot.llm_service import LLMService

    class FailingCompletions:
        async def create(self, **kwargs):
            raise _status_error(503)

    for enabled, cooldown in ((False, 90), (True, 0)):
        llm = _llm_with_providers()
        llm.emotion_provider = "deepseek"
        llm.emotion_model = "emotion-y"
        llm.fallback.enabled = enabled
        llm.fallback.cooldown_seconds = cooldown
        llm.fallback.scenarios = {
            "emotion": {"mode": "primary_only", "targets": []},
        }

        svc = object.__new__(LLMService)
        svc._cfg = SimpleNamespace(llm=llm)
        svc._provider_clients = {
            "deepseek": SimpleNamespace(
                chat=SimpleNamespace(completions=FailingCompletions()),
            ),
        }
        svc._client_identities = {}
        svc._emotion_client = None
        svc._fallback_cooldowns = {}

        assert await svc.analyze_emotion("test") is None
        assert svc._fallback_cooldowns == {}


async def test_hot_sync_stale_failure_does_not_cool_replaced_provider():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    old_target = _ChatTarget(SimpleNamespace(name="old"), "m1", "p1", ("k-old", "u-old"))
    new_target = _ChatTarget(SimpleNamespace(name="new"), "m1", "p1", ("k-new", "u-new"))
    backup = _ChatTarget(SimpleNamespace(name="backup"), "m2", "p2", ("k2", "u2"))

    # A request captured before sync_config can fail after the provider is replaced.
    svc._note_fallback_failure(old_target, _status_error(503), True, 90)

    assert svc._ordered_fallback_targets([new_target, backup], True) == [new_target, backup]
    assert svc._ordered_fallback_targets([old_target, backup], True) == [backup, old_target]


async def test_non_retryable_failure_does_not_cross_provider():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    primary = _ChatTarget(SimpleNamespace(), "m1", "p1", ("k1", "u1"))
    backup = _ChatTarget(SimpleNamespace(), "m2", "p2", ("k2", "u2"))
    calls = []

    async def operation(target):
        calls.append(target.provider_id)
        raise _status_error(401)

    result, target, error = await svc._request_with_fallback(
        [primary, backup], operation, True, 90,
    )
    assert result is None and target.provider_id == "p1" and error is not None
    assert calls == ["p1"]
    assert svc._fallback_cooldowns == {}


async def test_non_retryable_after_transient_skips_to_next_provider():
    from mohobot.llm_service import LLMService, _ChatTarget

    svc = object.__new__(LLMService)
    svc._fallback_cooldowns = {}
    targets = [
        _ChatTarget(SimpleNamespace(), f"m{i}", f"p{i}", (f"k{i}", f"u{i}"))
        for i in range(3)
    ]
    calls = []

    async def operation(target):
        calls.append(target.provider_id)
        if target.provider_id == "p0":
            raise _status_error(503)
        if target.provider_id == "p1":
            raise _status_error(401)
        return "ok"

    result, target, error = await svc._request_with_fallback(targets, operation, True, 90)
    assert (result, target.provider_id, error) == ("ok", "p2", None)
    assert calls == ["p0", "p1", "p2"]


class _BrokenStream:
    def __init__(self, error):
        self.error = error
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise self.error

    async def aclose(self):
        self.closed = True


class _TextStream:
    def __init__(self, text):
        self._text = text

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._text is None:
            raise StopAsyncIteration
        text, self._text = self._text, None
        delta = SimpleNamespace(content=text, tool_calls=None)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta)])


class _DelayedTextStream:
    def __init__(self, delays_and_text):
        self._items = list(delays_and_text)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        delay, text = self._items.pop(0)
        if delay:
            await asyncio.sleep(delay)
        delta = SimpleNamespace(content=text, tool_calls=None)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta)])


class _StreamCompletions:
    def __init__(self, streams):
        self.streams = list(streams)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        stream = self.streams.pop(0)
        if isinstance(stream, BaseException):
            raise stream
        return stream


async def test_vision_custom_route_retries_with_explicit_model():
    from mohobot.llm_service import LLMService

    class VisionCompletions:
        def __init__(self, fail):
            self.fail = fail
            self.calls = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            if self.fail:
                raise _status_error(503)
            message = SimpleNamespace(content="图片描述")
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    llm = _llm_with_providers()
    llm.vision_provider = "snowluma"
    llm.fallback.scenarios = {
        "vision": {"mode": "custom", "targets": [{"provider": "deepseek", "model": "vision-x"}]},
    }
    svc = object.__new__(LLMService)
    primary = VisionCompletions(fail=True)
    backup = VisionCompletions(fail=False)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = {
        "snowluma": SimpleNamespace(chat=SimpleNamespace(completions=primary)),
        "deepseek": SimpleNamespace(chat=SimpleNamespace(completions=backup)),
    }
    svc._client_identities = {}
    svc._vision_client = None
    svc._vision_available = True
    svc._fallback_cooldowns = {}

    async def record_usage(*args, **kwargs):
        return None

    svc._record_usage = record_usage
    result = await svc.describe_image("https://image.example/image.png")
    assert result == "图片描述"
    assert [call["model"] for call in primary.calls] == ["gpt-4o"]
    assert [call["model"] for call in backup.calls] == ["vision-x"]


async def test_stream_custom_budget_does_not_cut_off_after_visible_output():
    from mohobot.llm_service import LLMService
    from mohobot import llm_service as llm_service_module

    target = SimpleNamespace(chat=SimpleNamespace(completions=_StreamCompletions([
        _DelayedTextStream([(0, "首段"), (0.06, "尾段")]),
    ])))
    svc = object.__new__(LLMService)
    llm = _llm_with_providers()
    llm.chat_provider = "snowluma"
    llm.fallback.enabled = True
    llm.fallback.scenarios = {"chat": {"mode": "custom", "targets": [
        {"provider": "deepseek", "model": "backup-model"},
    ]}}
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = {"snowluma": target, "deepseek": SimpleNamespace()}
    svc._client_identities = {}
    svc._available = True
    svc._fallback_cooldowns = {}
    svc._tools_schemas = []
    svc._current_tools_schemas = lambda: []

    async def build_messages(*args, **kwargs):
        return [{"role": "user", "content": "hello"}]

    async def record_usage(*args, **kwargs):
        return None

    svc._build_messages = build_messages
    svc._record_usage = record_usage
    original_budget = llm_service_module._CUSTOM_FALLBACK_BUDGET["chat"]
    llm_service_module._CUSTOM_FALLBACK_BUDGET["chat"] = 0.02
    try:
        chunks = [chunk async for chunk in svc.chat_stream("bot", None, [], {})]
    finally:
        llm_service_module._CUSTOM_FALLBACK_BUDGET["chat"] = original_budget

    assert chunks == [("首段", False), ("尾段", False), ("", True)]


async def test_stream_first_non_retryable_does_not_start_fallback():
    from mohobot.llm_service import LLMService

    clients = {
        provider: SimpleNamespace(chat=SimpleNamespace(completions=_StreamCompletions([
            _BrokenStream(_status_error(401)) if provider == "snowluma" else _TextStream("should not run"),
        ])))
        for provider in ("snowluma", "deepseek")
    }
    llm = _llm_with_providers()
    llm.chat_provider = "snowluma"
    llm.fallback.enabled = True
    svc = object.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = clients
    svc._client_identities = {}
    svc._available = True
    svc._fallback_cooldowns = {}
    svc._tools_schemas = []
    svc._current_tools_schemas = lambda: []

    async def build_messages(*args, **kwargs):
        return [{"role": "user", "content": "hello"}]

    async def record_usage(*args, **kwargs):
        return None

    svc._build_messages = build_messages
    svc._record_usage = record_usage
    chunks = [chunk async for chunk in svc.chat_stream("bot", None, [], {})]
    assert len(clients["snowluma"].chat.completions.calls) == 1
    assert clients["deepseek"].chat.completions.calls == []
    assert chunks[-1][1] is True


async def test_stream_non_retryable_after_transient_skips_to_next_provider():
    from mohobot.llm_service import LLMService

    streams = [
        _BrokenStream(_status_error(503)),
        _BrokenStream(_status_error(401)),
        _TextStream("third target"),
    ]
    clients = {
        provider: SimpleNamespace(chat=SimpleNamespace(
            completions=_StreamCompletions([stream]),
        ))
        for provider, stream in zip(("snowluma", "deepseek", "p3"), streams)
    }
    llm = _llm_with_providers()
    llm.providers.append({
        "id": "p3", "name": "P3", "base_url": "https://p3.invalid/v1",
        "api_key": "k3", "default_model": "m3", "models": ["m3"],
    })
    llm.chat_provider = "snowluma"
    llm.fallback.enabled = True
    svc = object.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = clients
    svc._client_identities = {}
    svc._available = True
    svc._fallback_cooldowns = {}
    svc._tools_schemas = []
    svc._current_tools_schemas = lambda: []

    async def build_messages(*args, **kwargs):
        return [{"role": "user", "content": "hello"}]

    async def record_usage(*args, **kwargs):
        return None

    svc._build_messages = build_messages
    svc._record_usage = record_usage
    chunks = [chunk async for chunk in svc.chat_stream("bot", None, [], {})]
    assert chunks == [("third target", False), ("", True)]


async def test_stream_iterator_failure_retries_before_visible_output():
    from mohobot.llm_service import LLMService

    broken = _BrokenStream(_status_error(503))
    p1 = SimpleNamespace(chat=SimpleNamespace(completions=_StreamCompletions([broken])))
    p2 = SimpleNamespace(chat=SimpleNamespace(
        completions=_StreamCompletions([_TextStream("备用成功")])
    ))
    llm = _llm_with_providers()
    llm.chat_provider = "snowluma"
    llm.fallback.enabled = True
    svc = object.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm)
    svc._provider_clients = {"snowluma": p1, "deepseek": p2}
    svc._client_identities = {}
    svc._available = True
    svc._fallback_cooldowns = {}
    svc._tools_schemas = []
    svc._current_tools_schemas = lambda: []

    async def build_messages(*args, **kwargs):
        return [{"role": "user", "content": "hello"}]

    async def record_usage(*args, **kwargs):
        return None

    svc._build_messages = build_messages
    svc._record_usage = record_usage
    chunks = [chunk async for chunk in svc.chat_stream("bot", None, [], {})]

    assert chunks == [("备用成功", False), ("", True)]
    assert broken.closed is True
    assert len(p1.chat.completions.calls) == 1
    assert len(p2.chat.completions.calls) == 1
