"""识图模式回归: describe(默认) 与 direct(多模态直传) 的请求构造与失败回退。

Fake 掉 OpenAI 客户端, 不联网。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.models.config import LLMConfig, _normalize_vision_mode  # noqa: E402


def test_normalize_vision_mode():
    assert _normalize_vision_mode("direct") == "direct"
    assert _normalize_vision_mode("DIRECT") == "direct"
    assert _normalize_vision_mode("describe") == "describe"
    assert _normalize_vision_mode("") == "describe"
    assert _normalize_vision_mode(None) == "describe"
    assert _normalize_vision_mode("bogus") == "describe"
    assert LLMConfig().vision_mode == "describe", "默认必须是 describe, 不改变既有行为"


def _image_event(url: str = "https://img.example/a.jpg"):
    from mohobot.models.onebot import PrivateMessageEvent

    raw = {
        "time": 1700000000, "self_id": 111, "post_type": "message",
        "message_type": "private", "sub_type": "friend", "message_id": 1,
        "user_id": 10001,
        "message": [
            {"type": "text", "data": {"text": "看看这个"}},
            {"type": "image", "data": {"url": url}},
        ],
        "raw_message": "看看这个", "font": 0,
        "sender": {"user_id": 10001, "nickname": "张三"},
    }
    event = PrivateMessageEvent.from_dict(raw)
    return event


def _stub_service(
    mode: str, captured: list, fail_first: bool = False, llm=None, fail_second=None,
):
    """最小 LLMService: 只借用 _prepare_messages/_build_messages 与 chat()。"""
    from mohobot.llm_service import LLMService

    svc = LLMService.__new__(LLMService)
    svc._cfg = SimpleNamespace(llm=llm or LLMConfig(vision_mode=mode))
    svc._image_cache = None
    svc._song_annotator = None
    svc._vision_available = True
    svc._vision_client = object()
    svc._available = True
    svc._retired_clients = []

    async def _describe(url, bot_config=None):
        captured.append(("describe", url))
        return "一张风景照"
    svc._describe_image_for_text = _describe

    def _tools():
        return None
    svc._current_tools_schemas = _tools

    calls = {"n": 0}

    class _Completions:
        async def create(self, **kwargs):
            calls["n"] += 1
            captured.append(("request", kwargs.get("messages")))
            if fail_first and calls["n"] == 1:
                raise RuntimeError("400 model does not support image input")
            if fail_second is not None and calls["n"] == 2:
                raise fail_second
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="好的", tool_calls=None))],
                usage=None,
            )

    svc._chat_client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))

    async def _record(*args, **kwargs):
        return None
    svc._record_usage = _record

    def _persona(cfg=None):
        return {"content": "PERSONA"}
    svc.resolve_bot_persona = _persona
    return svc


async def test_describe_mode_does_not_send_image():
    captured: list = []
    svc = _stub_service("describe", captured)
    await svc.chat("bot_001", _image_event(), [], {})
    kinds = [k for k, *_ in captured]
    assert kinds[0] == "describe", kinds
    messages = next(v for k, v in captured if k == "request")
    user = [m for m in messages if m["role"] == "user"][-1]
    assert isinstance(user["content"], str), "describe 模式不能发多模态结构"
    assert "一张风景照" in user["content"]


async def test_direct_mode_sends_image_and_skips_vision_call():
    captured: list = []
    svc = _stub_service("direct", captured)
    await svc.chat("bot_001", _image_event(), [], {})
    assert not any(k == "describe" for k, *_ in captured), "direct 模式不应再调用视觉模型"
    messages = next(v for k, v in captured if k == "request")
    user = [m for m in messages if m["role"] == "user"][-1]
    assert isinstance(user["content"], list), user["content"]
    assert any(p.get("type") == "image_url" for p in user["content"])
    assert any(p.get("type") == "text" and "看看这个" in p.get("text", "") for p in user["content"])


async def test_direct_mode_falls_back_to_describe_on_failure():
    captured: list = []
    svc = _stub_service("direct", captured, fail_first=True)
    reply, _ = await svc.chat("bot_001", _image_event(), [], {})
    assert reply == "好的", reply
    assert any(k == "describe" for k, *_ in captured), "失败后必须回退 describe"
    requests = [v for k, v in captured if k == "request"]
    assert len(requests) == 2, requests
    assert isinstance(requests[0][-1]["content"], list), "首次应为多模态"
    assert isinstance(requests[1][-1]["content"], str), "回退后应为纯文本"


async def test_direct_stream_downgrade_failure_does_not_cool_chat_target():
    import httpx
    from openai import APIStatusError

    captured = []
    service = _stub_service("direct", captured)
    calls = []

    def status_error():
        response = httpx.Response(
            503, request=httpx.Request("POST", "https://chat.invalid/v1/chat/completions"),
        )
        return APIStatusError("upstream unavailable", response=response, body=None)

    class Completions:
        async def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("400 model does not support image input")
            raise status_error()

    service._chat_client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    service._client_identities = {}
    service._fallback_cooldowns = {}
    service._tools_schemas = []
    service._current_tools_schemas = lambda: []

    chunks = [chunk async for chunk in service.chat_stream("bot_001", _image_event(), [], {})]

    assert len(calls) == 2
    assert isinstance(calls[0]["messages"][-1]["content"], list)
    assert isinstance(calls[1]["messages"][-1]["content"], str)
    assert chunks[-1][1] is True
    assert service._fallback_cooldowns == {}


async def test_direct_mode_downgrade_uses_configured_vision_backup():
    import httpx
    from openai import APIStatusError
    from mohobot.llm_service import LLMService

    def status_error(status):
        response = httpx.Response(status, request=httpx.Request("POST", "https://vision.invalid/v1/chat/completions"))
        return APIStatusError(f"upstream {status}", response=response, body=None)

    llm = LLMConfig(vision_mode="direct", chat_model="chat-model", vision_model="vision-primary")
    llm.providers = [
        {"id": "chat", "name": "Chat", "base_url": "https://chat.invalid/v1",
         "api_key": "chat-key", "default_model": "chat-model", "models": ["chat-model"]},
        {"id": "vision-primary", "name": "Vision primary", "base_url": "https://vision.invalid/v1",
         "api_key": "vision-key", "default_model": "vision-primary-model",
         "models": ["vision-primary-model"]},
        {"id": "vision-backup", "name": "Vision backup", "base_url": "https://vision-backup.invalid/v1",
         "api_key": "backup-key", "default_model": "vision-backup-model",
         "models": ["vision-backup-model"]},
    ]
    llm.chat_provider = "chat"
    llm.vision_provider = "vision-primary"
    llm.fallback.scenarios = {
        "chat": {"mode": "primary_only", "targets": []},
        "vision": {"mode": "custom", "targets":[
            {"provider": "vision-backup", "model": "vision-backup-model"},
        ]},
    }
    captured = []
    service = _stub_service("direct", captured, fail_first=True, llm=llm)
    vision_primary = _stub_vision_completions([status_error(503)])
    vision_backup = _stub_vision_completions(["图片来自 Vision 备用"])
    service._provider_clients = {
        "chat": service._chat_client,
        "vision-primary": SimpleNamespace(chat=SimpleNamespace(completions=vision_primary)),
        "vision-backup": SimpleNamespace(chat=SimpleNamespace(completions=vision_backup)),
    }
    del service._describe_image_for_text  # exercise the real Vision strategy path
    service._client_identities = {}
    service._vision_client = service._provider_clients["vision-primary"]
    service._vision_available = True
    service._fallback_cooldowns = {}

    async def record_usage(*args, **kwargs):
        return None
    service._record_usage = record_usage

    reply, _ = await LLMService.chat(service, "bot_001", _image_event(), [], {})
    assert reply == "好的", reply
    requests = [entry for entry in captured if entry[0] == "request"]
    assert isinstance(requests[0][1][-1]["content"], list)
    assert isinstance(requests[1][1][-1]["content"], str)
    assert "图片来自 Vision 备用" in requests[1][1][-1]["content"]
    assert [call["model"] for call in vision_primary.calls] == ["vision-primary-model"]
    assert [call["model"] for call in vision_backup.calls] == ["vision-backup-model"]
    cooldown_keys = list(service._fallback_cooldowns)
    assert all(key[0] == "vision-primary" for key in cooldown_keys), cooldown_keys
    assert all(key[0] != "chat" for key in cooldown_keys), "multimodal-only Chat failure must not cool that target"


class _VisionCompletions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))], usage=None,
        )


def _stub_vision_completions(outcomes):
    return _VisionCompletions(outcomes)


async def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        if asyncio.iscoroutinefunction(fn):
            await fn()
        else:
            fn()
        print(f"PASS {fn.__name__}")
    print("\nALL VISION DIRECT MODE TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
