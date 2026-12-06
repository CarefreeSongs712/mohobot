"""Bounded sent-message ownership window shared by one bot's transports."""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Callable


SENT_MESSAGE_TTL_SECONDS = 7 * 24 * 60 * 60
SENT_MESSAGE_CHAT_CAPACITY = 2_048
SENT_MESSAGE_TOTAL_CAPACITY = 32_768

_ChatKey = tuple[str, str]
_MessageKey = tuple[_ChatKey, str]


class SentMessageStore:
    """Keep unique IDs in recording order, with all pruning state in one object.

    Queries never change retention. Each removal updates both indexes, so duplicate
    recordings cannot accumulate stale expiration records. Accesses inspect only
    the oldest global entries until the first unexpired ID; pruning is amortized
    constant work per recorded or removed ID and needs no background task.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock if clock is not None else time.monotonic
        self._chats: dict[_ChatKey, OrderedDict[str, None]] = {}
        self._messages: OrderedDict[_MessageKey, float] = OrderedDict()

    def record(self, chat_type: str, chat_id: int | str, message_id: int | str) -> None:
        now = self._clock()
        self._prune_expired(now)
        chat = (str(chat_type), str(chat_id))
        mid = str(message_id)
        bucket = self._chats.setdefault(chat, OrderedDict())
        bucket[mid] = None
        bucket.move_to_end(mid)
        key = (chat, mid)
        self._messages[key] = now
        self._messages.move_to_end(key)

        while len(bucket) > SENT_MESSAGE_CHAT_CAPACITY:
            self._remove((chat, next(iter(bucket))))
        while len(self._messages) > SENT_MESSAGE_TOTAL_CAPACITY:
            self._remove(next(iter(self._messages)))

    def contains(self, chat_type: str, chat_id: int | str, message_id: int | str) -> bool:
        self._prune_expired(self._clock())
        bucket = self._chats.get((str(chat_type), str(chat_id)))
        return bucket is not None and str(message_id) in bucket

    def _prune_expired(self, now: float) -> None:
        cutoff = now - SENT_MESSAGE_TTL_SECONDS
        while self._messages:
            oldest = next(iter(self._messages))
            if self._messages[oldest] > cutoff:
                break
            self._remove(oldest)

    def _remove(self, key: _MessageKey) -> None:
        del self._messages[key]
        chat, mid = key
        bucket = self._chats[chat]
        del bucket[mid]
        if not bucket:
            del self._chats[chat]
