"""Lookup preparation must not publish a partial or failed knowledge generation."""

import asyncio
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.knowledge.service import KnowledgeService
from mohobot.knowledge.index_store import KnowledgeIndexStore
from mohobot.models.config import KnowledgeConfig


class _Embedding:
    model = "lookup-publication-test"
    base_url = "https://lookup.invalid/v1"

    def __init__(self):
        self.vector = [1.0, 0.0]

    async def embed(self, texts):
        return [self.vector for _ in texts]

    async def close(self):
        pass


def _write_lookup(source, prefix="old", aliases=None):
    (source / "index.json").write_text(json.dumps({
        "singers": [
            {"name": prefix + " first", "aliases": [prefix + " alias"]},
            {"name": prefix + " second", "aliases": [] if aliases is None else aliases},
        ],
    }), encoding="utf-8")


async def _fixture(root):
    source = root / "source"
    source.mkdir()
    (source / "a.md").write_text("# original\nold body\n", encoding="utf-8")
    _write_lookup(source)
    provider = _Embedding()
    service = KnowledgeService(
        KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite")),
        embedding_provider=provider,
    )
    await service.startup()
    assert "error" not in await service.reindex()
    return source, provider, service


def _snapshot(service):
    return (
        service._store.load_chunks(), copy.deepcopy(service._chunks),
        service._matrix.copy(), copy.deepcopy(service._lookup_entries),
        copy.deepcopy(service._state["last_stats"]), service._state["last_indexed_at"],
        service._store.get_meta("last_indexed_at"), service._generation,
    )


def _assert_previous_generation(service, old):
    disk, chunks, matrix, lookup, stats, indexed_at, disk_time, generation = old
    assert service._store.load_chunks() == disk, "failed lookup committed a new durable generation"
    assert service._chunks == chunks
    np.testing.assert_array_equal(service._matrix, matrix)
    assert service._lookup_entries == lookup, "lookup exposed a partial new list"
    assert service._state["last_stats"] == stats
    assert service._state["last_indexed_at"] == indexed_at
    assert service._store.get_meta("last_indexed_at") == disk_time
    assert service._generation == generation
    assert service._state["ready"]


async def test_invalid_lookup_preserves_whole_generation_then_normal_retry_recovers():
    with tempfile.TemporaryDirectory() as td:
        source, provider, service = await _fixture(Path(td))
        try:
            old = _snapshot(service)
            provider.vector = [0.0, 0.0, 1.0]
            (source / "a.md").write_text("# replacement\nnew, longer body\n", encoding="utf-8")
            _write_lookup(source, "new", aliases=7)
            result = await service.reindex(force=True)
            assert "error" in result
            assert service._state["error"]
            _assert_previous_generation(service, old)
            assert service.lookup("old alias")["matches"][0]["name"] == "old first"
            _write_lookup(source, "new", aliases=["new second alias"])
            result = await service.reindex()
            assert "error" not in result, result
            assert service._matrix.shape[1] == 3
            assert service._state["error"] is None
            assert service.lookup("new second alias")["matches"][0]["name"] == "new second"
            assert "error" in service.lookup("old alias")
            assert result["chunks"] == len(service._chunks) == service._store.count_chunks()
        finally:
            await service.close()


async def _gated_lookup(fail):
    with tempfile.TemporaryDirectory() as td:
        source, provider, service = await _fixture(Path(td))
        release, entered = threading.Event(), asyncio.Event()
        task = None
        loop = asyncio.get_running_loop()
        try:
            old = _snapshot(service)
            provider.vector = [0.0, 0.0, 1.0]
            _write_lookup(source, "new", aliases=7 if fail else ["new second alias"])
            # The fallback exercises the original post-commit implementation for red evidence.
            method = "_build_lookup" if hasattr(service, "_build_lookup") else "_refresh_lookup"
            original = getattr(service, method)

            def gated(*args):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise TimeoutError("test did not release lookup preparation")
                return original(*args)

            setattr(service, method, gated)
            task = asyncio.create_task(service.reindex(force=True))
            await asyncio.wait_for(entered.wait(), 2)
            if not fail:
                _assert_previous_generation(service, old)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0.01)
            assert not task.done(), "cancellation detached the lookup preparation worker"
            assert service._lock.locked()
            assert service._provider_inflight.get(provider) == 1
            release.set()
            outcome = (await asyncio.gather(task, return_exceptions=True))[0]
            assert isinstance(outcome, asyncio.CancelledError)
            assert not service._state["indexing"]
            assert not service._provider_inflight
            if fail:
                assert service._state["error"], "cancellation hid lookup failure from service status"
                _assert_previous_generation(service, old)
            else:
                assert service._state["error"] is None
                assert service._matrix.shape[1] == 3
                assert service.lookup("new second alias")["matches"][0]["name"] == "new second"
                assert {len(row["embedding"]) // 4 for row in service._store.load_chunks()} == {3}
        finally:
            release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await service.close()


async def test_cancelled_lookup_failure_records_error_and_preserves_previous_generation():
    await _gated_lookup(fail=True)


async def test_lookup_preparation_keeps_old_snapshot_visible_and_drains_cancellation():
    await _gated_lookup(fail=False)


async def test_invalid_startup_lookup_closes_open_store_and_owned_provider():
    stores, providers = [], []

    class TrackingStore(KnowledgeIndexStore):
        def __init__(self, path):
            super().__init__(path)
            stores.append(self)

    class OwnedEmbedding(_Embedding):
        def __init__(self, **kwargs):
            super().__init__()
            self.closed = False
            providers.append(self)

        async def close(self):
            self.closed = True

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        (source / "index.json").write_text('{"singers":', encoding="utf-8")
        service = KnowledgeService(KnowledgeConfig(
            source_dir=str(source), index_dir=str(root / "index.sqlite"),
            embedding_base_url="https://lookup.invalid/v1", embedding_model="synthetic",
            embedding_api_key="synthetic-not-a-secret",
        ))
        try:
            with patch("mohobot.knowledge.service.KnowledgeIndexStore", TrackingStore), \
                    patch("mohobot.knowledge.service.EmbeddingProvider", OwnedEmbedding):
                try:
                    await service.startup()
                except ValueError:
                    pass
                else:
                    raise AssertionError("malformed startup lookup was accepted")
            assert len(stores) == len(providers) == 1
            assert stores[0]._conn is None, "failed lookup left SQLite open"
            assert service._store is None
            assert providers[0].closed
        finally:
            await service.close()
            for store in stores:
                store.close()


async def test_large_finite_query_keeps_cosine_direction_without_float32_overflow():
    class DirectionEmbedding(_Embedding):
        async def embed(self, texts):
            return [([2e20, 0.0] if text == "large query" else
                     [0.0, 1.0] if "perpendicular" in text else [1.0, 0.0])
                    for text in texts]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        for title in ("parallel", "perpendicular"):
            (source / (title + ".md")).write_text(f"# {title}\n{title} body\n", encoding="utf-8")
        service = KnowledgeService(
            KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite")),
            embedding_provider=DirectionEmbedding(),
        )
        try:
            await service.startup()
            assert "error" not in await service.reindex()
            with np.errstate(over="raise", invalid="raise"):
                result = await service.search("large query", top_n=2)
            assert "error" not in result, result
            assert [(row["title"], row["score"]) for row in result["results"]] == [
                ("parallel", 1.0), ("perpendicular", 0.0),
            ]
        finally:
            await service.close()
