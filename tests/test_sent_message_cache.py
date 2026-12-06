"""Sent-message ownership bounds with controlled clocks and fake transports only.

Every top-level test takes no fixtures so the legacy runner executes all cases.
"""
from __future__ import annotations

import sys
import tempfile
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.bot_manager import BotInstance, BotManager
from mohobot.message_handler import MessageHandler
from mohobot.models.config import BotConfig
from mohobot.models.onebot import GroupMessageEvent
from mohobot.services.sent_messages import (
    SENT_MESSAGE_CHAT_CAPACITY,
    SENT_MESSAGE_TOTAL_CAPACITY,
    SENT_MESSAGE_TTL_SECONDS,
    SentMessageStore,
)


class _Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class _Socket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _GateWS:
    def __init__(self, manager):
        self._bot_manager = manager
        self.api_calls = []

    async def send_to_bot(self, *args, **kwargs):
        self.api_calls.append((args, kwargs))
        raise AssertionError("group ownership gate must not query old message IDs")


def _bot(clock=None, *, bot_id="bot_001", qq=111):
    instance = BotInstance(bot_id, _Socket(), BotConfig(bot_id=bot_id, qq=qq))
    if clock is not None:
        instance._sent_messages = SentMessageStore(clock=clock)
    return instance


def _assert_consistent(store):
    assert len(store._messages) <= SENT_MESSAGE_TOTAL_CAPACITY
    indexed = set()
    for chat, bucket in store._chats.items():
        assert 0 < len(bucket) <= SENT_MESSAGE_CHAT_CAPACITY
        indexed.update((chat, mid) for mid in bucket)
    assert indexed == set(store._messages)


def _event(message, *, group_id=42):
    return GroupMessageEvent.from_dict({
        "time": 1, "self_id": 111, "post_type": "message",
        "message_type": "group", "group_id": group_id,
        "message_id": 900, "user_id": 999, "message": message,
        "sender": {"user_id": 999, "nickname": "User"},
    })


def _quote(mid, text="", *, at=None, array=False):
    if array:
        message = [{"type": "reply", "data": {"id": str(mid)}}]
        if at is not None:
            message.append({"type": "at", "data": {"qq": str(at)}})
        message.append({"type": "text", "data": {"text": text}})
        return message
    mention = "" if at is None else f"[CQ:at,qq={at}]"
    return f"[CQ:reply,id={mid}]{mention}{text}"


def test_ids_are_isolated_by_bot_chat_and_type_and_normalize_numeric_ids():
    clock = _Clock()
    first = _bot(clock)
    second = _bot(clock, bot_id="bot_002", qq=222)
    assert first._sent_messages is not second._sent_messages
    assert first.record_sent_message("group", 42, -92) is None
    assert first.is_my_message("group", "42", "-92")
    assert not first.is_my_message("private", 42, -92)
    assert not first.is_my_message("group", 43, -92)
    assert not second.is_my_message("group", 42, -92)
    first.record_sent_message("private", "42", "-92")
    first.record_sent_message("group", 43, -92)
    second.record_sent_message("group", 42, 93)
    assert first.is_my_message("private", 42, -92)
    assert first.is_my_message("group", "43", "-92")
    assert not first.is_my_message("group", 42, 93)
    assert len(first._sent_messages._messages) == 3
    assert len(second._sent_messages._messages) == 1
    _assert_consistent(first._sent_messages)
    _assert_consistent(second._sent_messages)


def test_default_monotonic_ttl_expires_at_boundary_without_query_refresh():
    assert SENT_MESSAGE_TTL_SECONDS == 604_800
    assert SENT_MESSAGE_CHAT_CAPACITY == 2_048
    assert SENT_MESSAGE_TOTAL_CAPACITY == 32_768
    clock = _Clock()
    with patch("mohobot.services.sent_messages.time.monotonic", clock):
        instance = _bot()
    instance.record_sent_message("group", 1, 10)
    instance.record_sent_message("private", 2, 20)
    clock.now = 5
    instance.record_sent_message("group", 3, 30)
    # Large wall-clock changes must not affect the monotonic retention window.
    with patch("mohobot.bot_manager.time.time", return_value=10**12):
        clock.now = SENT_MESSAGE_TTL_SECONDS - 0.125
        assert instance.is_my_message("group", 1, 10)
    with patch("mohobot.bot_manager.time.time", return_value=-10**12):
        clock.now = SENT_MESSAGE_TTL_SECONDS
        assert not instance.is_my_message("group", 1, 10)
        assert not instance.is_my_message("private", 2, 20)
        assert instance.is_my_message("group", 3, 30)
    assert set(instance._sent_messages._chats) == {("group", "3")}
    clock.now += 5
    # A miss must also reclaim expired IDs in other, cold chats.
    assert not instance.is_my_message("group", 999, 999)
    assert instance._sent_messages._chats == {}
    assert instance._sent_messages._messages == {}


def test_duplicate_record_refreshes_time_and_order_without_counting_twice():
    clock = _Clock()
    instance = _bot(clock)
    instance.record_sent_message("group", 42, 1)
    clock.now = 1
    instance.record_sent_message("group", 42, 2)
    clock.now = 2
    instance.record_sent_message("group", "42", "1")
    store = instance._sent_messages
    assert len(store._messages) == 2
    assert list(store._chats[("group", "42")]) == ["2", "1"]
    assert list(store._messages) == [(("group", "42"), "2"), (("group", "42"), "1")]
    clock.now = SENT_MESSAGE_TTL_SECONDS + 1
    assert not instance.is_my_message("group", 42, 2)
    assert instance.is_my_message("group", 42, 1)
    clock.now += 1
    assert not instance.is_my_message("group", 42, 1)
    assert store._chats == {} and store._messages == {}
    # Re-recording an expired ID starts a fresh window and recreates one bucket.
    instance.record_sent_message("group", 42, 1)
    assert instance.is_my_message("group", 42, 1)
    _assert_consistent(store)


def test_sustained_duplicate_writes_keep_both_indexes_bounded():
    clock = _Clock()
    instance = _bot(clock)
    for index in range(SENT_MESSAGE_TOTAL_CAPACITY * 2):
        clock.now = index
        instance.record_sent_message("group", 42, 1 if index % 2 else "1")
        assert len(instance._sent_messages._messages) == 1
        assert len(instance._sent_messages._chats[("group", "42")]) == 1
    assert len(instance._sent_messages._chats) == 1
    _assert_consistent(instance._sent_messages)


def test_per_chat_capacity_uses_record_order_and_stays_bounded_after_many_writes():
    instance = _bot(_Clock())
    store = instance._sent_messages
    cap = SENT_MESSAGE_CHAT_CAPACITY
    for mid in range(cap):
        instance.record_sent_message("group", 42, mid)
    # Queries do not protect the oldest entry from capacity eviction.
    assert instance.is_my_message("group", 42, 0)
    instance.record_sent_message("group", 42, cap)
    assert not instance.is_my_message("group", 42, 0)
    # A duplicate refreshes order even when the clock has not advanced.
    instance.record_sent_message("group", 42, 1)
    instance.record_sent_message("group", 42, cap + 1)
    assert instance.is_my_message("group", 42, 1)
    assert not instance.is_my_message("group", 42, 2)
    for mid in range(cap + 2, cap * 4):
        instance.record_sent_message("group", 42, mid)
        assert len(store._chats[("group", "42")]) <= cap
        assert len(store._messages) <= cap
    assert len(store._messages) == cap
    assert not instance.is_my_message("group", 42, cap * 3 - 1)
    assert instance.is_my_message("group", 42, cap * 3)
    assert instance.is_my_message("group", 42, cap * 4 - 1)
    _assert_consistent(store)


def test_total_capacity_counts_unique_chat_ids_and_removes_empty_buckets():
    instance = _bot(_Clock())
    store = instance._sent_messages
    cap = SENT_MESSAGE_TOTAL_CAPACITY

    def record(chat):
        instance.record_sent_message("group" if chat % 2 else "private", chat, 1)

    for chat in range(cap):
        record(chat)
    assert instance.is_my_message("private", 0, 1)
    record(1)  # Refresh globally without adding a unique ID.
    record(cap)
    assert not instance.is_my_message("private", 0, 1)
    assert ("private", "0") not in store._chats
    assert instance.is_my_message("group", 1, 1)
    assert instance.is_my_message("private", 2, 1)
    record(cap + 1)
    assert not instance.is_my_message("private", 2, 1)
    for chat in range(cap + 2, cap * 3):
        record(chat)
        assert len(store._messages) <= cap
        assert len(store._chats) <= cap
    assert len(store._messages) == cap
    assert len(store._chats) == cap
    assert not instance.is_my_message("group", 1, 1)
    assert not instance.is_my_message("group", cap * 2 - 1, 1)
    assert instance.is_my_message("private", cap * 2, 1)
    _assert_consistent(store)


def test_record_prunes_expired_cold_chats_and_removes_empty_buckets():
    clock = _Clock()
    instance = _bot(clock)
    for chat in range(20):
        instance.record_sent_message("group", chat, 1)
        instance.record_sent_message("private", chat, 1)
    clock.now = SENT_MESSAGE_TTL_SECONDS
    instance.record_sent_message("group", 100, 2)
    assert set(instance._sent_messages._chats) == {("group", "100")}
    assert len(instance._sent_messages._messages) == 1
    _assert_consistent(instance._sent_messages)


def test_expiration_walks_only_the_expired_prefix_and_never_scans_chat_buckets():
    class CountedOrder(OrderedDict):
        visits = 0

        def __iter__(self):
            for key in super().__iter__():
                self.visits += 1
                yield key

        def items(self):
            raise AssertionError("expiration must not scan all items")

        def values(self):
            raise AssertionError("expiration must not scan all timestamps")

    class NoScanChats(dict):
        def __iter__(self):
            raise AssertionError("access must not scan all chats")

        def items(self):
            raise AssertionError("access must not scan all chat buckets")

        def values(self):
            raise AssertionError("access must not scan all chat buckets")

    clock = _Clock()
    instance = _bot(clock)
    for chat in range(256):
        instance.record_sent_message("group", chat, chat)
    clock.now = 1
    for chat in range(256, 512):
        instance.record_sent_message("group", chat, chat)
    store = instance._sent_messages
    order = store._messages = CountedOrder(store._messages)
    store._chats = NoScanChats(store._chats)
    for _ in range(10):
        assert instance.is_my_message("group", 511, 511)
    assert order.visits == 10
    clock.now = SENT_MESSAGE_TTL_SECONDS
    assert not instance.is_my_message("group", 0, 0)
    assert order.visits == 10 + 256 + 1
    assert len(order) == 256
    assert len(store._chats) == 256
    assert instance.is_my_message("group", 511, 511)
    assert order.visits == 10 + 256 + 2
    instance.record_sent_message("group", 511, 511)
    assert order.visits == 10 + 256 + 3


def test_split_peers_share_all_indexes_counts_and_expiration_state():
    for roles in (("Event", "API"), ("API", "Event")):
        with tempfile.TemporaryDirectory(prefix="mohobot-sent-ids-") as root:
            manager = BotManager(data_dir=root)
            manager.create_bot(qq=111)
            first = manager.register(111, _Socket(), client_role=roles[0])
            clock = _Clock()
            first._sent_messages = SentMessageStore(clock=clock)
            second = manager.register(111, _Socket(), client_role=roles[1])
            store = first._sent_messages
            assert second._sent_messages is store
            peers = (first, second)
            for mid in range(SENT_MESSAGE_CHAT_CAPACITY + 1):
                peers[mid % 2].record_sent_message("group", 42, mid)
            assert len(store._messages) == SENT_MESSAGE_CHAT_CAPACITY
            assert not second.is_my_message("group", 42, 0)
            assert first.is_my_message("group", 42, SENT_MESSAGE_CHAT_CAPACITY)
            for chat in range(SENT_MESSAGE_TOTAL_CAPACITY + 3):
                peers[chat % 2].record_sent_message("group", 100_000 + chat, 1)
                assert len(store._messages) <= SENT_MESSAGE_TOTAL_CAPACITY
            assert ("group", "42") not in store._chats
            _assert_consistent(store)
            clock.now = SENT_MESSAGE_TTL_SECONDS
            assert not second.is_my_message("group", 999_999, 1)
            assert first._sent_messages._messages == {}
            assert first._sent_messages._chats == {}


async def test_api_echo_records_ids_visible_to_event_peer_and_stays_bot_isolated():
    with tempfile.TemporaryDirectory(prefix="mohobot-sent-ids-") as root:
        manager = BotManager(data_dir=root)
        config = manager.create_bot(qq=111)
        event = manager.register(111, _Socket(), client_role="Event")
        clock = _Clock()
        event._sent_messages = SentMessageStore(clock=clock)
        api = manager.register(111, _Socket(), client_role="API")
        other_config = manager.create_bot(qq=222)
        other = manager.register(222, _Socket())
        assert manager.get(config.bot_id) is api
        assert manager.get(other_config.bot_id) is other
        for chat_type in ("group", "private"):
            echo = f"send:{chat_type}"
            manager._pending_sent[echo] = (config.bot_id, chat_type, "42")
            await manager.handle_api_response(config.bot_id, {
                "echo": echo, "status": "ok", "data": {"message_id": -92},
            })
            assert event.is_my_message(chat_type, 42, -92)
            assert not other.is_my_message(chat_type, 42, -92)
        assert manager._pending_sent == {}
        assert len(api._sent_messages._messages) == 2
        clock.now = SENT_MESSAGE_TTL_SECONDS
        assert not event.is_my_message("group", 42, -92)
        assert api._sent_messages._messages == {}
        assert api._sent_messages._chats == {}


def test_partial_reconnect_keeps_window_and_full_disconnect_creates_fresh_window():
    for roles in (("Event", "API"), ("API", "Event")):
        with tempfile.TemporaryDirectory(prefix="mohobot-sent-ids-") as root:
            manager = BotManager(data_dir=root)
            config = manager.create_bot(qq=111)
            first = manager.register(111, _Socket(), client_role=roles[0])
            first._sent_messages = SentMessageStore(clock=_Clock())
            second = manager.register(111, _Socket(), client_role=roles[1])
            store = first._sent_messages
            first.record_sent_message("group", 42, -92)
            replacement = manager.register(111, _Socket(), client_role=roles[0])
            assert first.stale and first.ws.closed
            assert replacement._sent_messages is store
            assert second._sent_messages is store
            manager.unregister(first)  # Retired socket cannot remove its replacement.
            assert manager.is_current(replacement)
            assert replacement.is_my_message("group", 42, -92)
            manager.unregister(second)
            rejoined = manager.register(111, _Socket(), client_role=roles[1])
            assert rejoined._sent_messages is store
            assert rejoined.is_my_message("group", 42, -92)
            manager.unregister(replacement)
            assert manager.get(config.bot_id) is rejoined
            assert rejoined.is_my_message("group", 42, -92)
            manager.unregister(rejoined)
            assert manager.get(config.bot_id) is None
            assert str(config.qq) not in manager._connections
            fresh = manager.register(111, _Socket(), client_role=roles[0])
            assert fresh._sent_messages is not store
            assert not fresh.is_my_message("group", 42, -92)
            fresh.record_sent_message("group", 42, 93)
            peer = manager.register(111, _Socket(), client_role=roles[1])
            assert peer._sent_messages is fresh._sent_messages
            assert peer.is_my_message("group", 42, 93)
            assert not peer.is_my_message("group", 42, -92)


async def test_expired_quotes_stop_triggering_without_changing_other_group_gate_routes():
    with tempfile.TemporaryDirectory(prefix="mohobot-sent-ids-") as root:
        manager = BotManager(data_dir=root)
        clock = _Clock()
        own = _bot(clock)
        other = _bot(clock, bot_id="bot_002", qq=222)
        manager._bots = {own.bot_id: own, other.bot_id: other}
        ws = _GateWS(manager)
        handler = MessageHandler.__new__(MessageHandler)
        handler._ws = ws
        own.record_sent_message("group", 42, -92)
        own.record_sent_message("private", 42, 93)
        own.record_sent_message("group", 43, 94)
        other.record_sent_message("group", 42, 95)
        for array in (False, True):
            for mid in (93, 94, 95, 96):
                assert not await handler._should_respond_to_group(
                    own.bot_id, _event(_quote(mid, array=array)),
                )
            clock.now = SENT_MESSAGE_TTL_SECONDS - 0.125
            assert await handler._should_respond_to_group(
                own.bot_id, _event(_quote(-92, array=array)),
            )
        clock.now = SENT_MESSAGE_TTL_SECONDS
        for array in (False, True):
            expired = _event(_quote(-92, array=array))
            assert not await handler._is_reply_to_bot(own.bot_id, expired)
            assert not await handler._should_respond_to_group(own.bot_id, expired)
            for text, at, expected in (
                ("/help", None, True), (" PiNg ", None, True),
                ("hello", 111, True), ("hello", 222, False),
                ("hello", "all", False), ("hello", None, False),
            ):
                event = _event(_quote(-92, text, at=at, array=array))
                assert await handler._should_respond_to_group(own.bot_id, event) is expected
        own.record_sent_message("group", 42, -93)
        for array in (False, True):
            assert await handler._should_respond_to_group(
                own.bot_id, _event(_quote(-93, array=array)),
            )
        assert ws.api_calls == []


async def test_capacity_evicted_quotes_stop_triggering_and_retained_quotes_still_work():
    with tempfile.TemporaryDirectory(prefix="mohobot-sent-ids-") as root:
        manager = BotManager(data_dir=root)
        own = _bot(_Clock())
        manager._bots[own.bot_id] = own
        ws = _GateWS(manager)
        handler = MessageHandler.__new__(MessageHandler)
        handler._ws = ws
        own.record_sent_message("group", 42, -92)
        for mid in range(SENT_MESSAGE_CHAT_CAPACITY):
            own.record_sent_message("group", 42, mid)
        for array in (False, True):
            assert not await handler._should_respond_to_group(
                own.bot_id, _event(_quote(-92, array=array)),
            )
            assert await handler._should_respond_to_group(
                own.bot_id, _event(_quote(SENT_MESSAGE_CHAT_CAPACITY - 1, array=array)),
            )
        own.record_sent_message("group", 42, -93)
        for chat in range(SENT_MESSAGE_TOTAL_CAPACITY):
            own.record_sent_message("group", 100_000 + chat, 1)
        for array in (False, True):
            assert not await handler._should_respond_to_group(
                own.bot_id, _event(_quote(-93, array=array)),
            )
            assert await handler._should_respond_to_group(
                own.bot_id, _event(_quote(1, array=array),
                                   group_id=100_000 + SENT_MESSAGE_TOTAL_CAPACITY - 1),
            )
        assert ("group", "42") not in own._sent_messages._chats
        assert ws.api_calls == []
        _assert_consistent(own._sent_messages)
