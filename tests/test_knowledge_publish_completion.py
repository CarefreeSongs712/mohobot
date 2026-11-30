"""Committed knowledge publication is owned until disk, memory and lookup settle."""

import asyncio
from pathlib import Path
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.knowledge.service import KnowledgeService
from mohobot.models.config import KnowledgeConfig


class _Embedding:
    model = "publication-test-model"
    base_url = "https://publication.invalid/v1"
    vector = [1.0, 0.0]

    async def embed(self, texts):
        return [self.vector for _ in texts]

    async def close(self):
        pass


async def _cancelled_publication(gate_name):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        (source / "a.md").write_text("# a\ncontent\n", encoding="utf-8")
        provider = _Embedding()
        service = KnowledgeService(
            KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite")),
            embedding_provider=provider,
        )
        await service.startup()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        rebuilding = None
        try:
            assert "error" not in await service.reindex()
            original = (service._store.replace_generation if gate_name == "commit_return"
                        else service._refresh_lookup)

            def delayed(*args):
                result = original(*args)
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise TimeoutError("test did not release publication worker")
                return result

            if gate_name == "commit_return":
                service._store.replace_generation = delayed
            else:
                service._refresh_lookup = delayed
            provider.vector = [0.0, 0.0, 1.0]
            rebuilding = asyncio.create_task(service.reindex(force=True))
            await asyncio.wait_for(entered.wait(), 2)
            rebuilding.cancel()
            await asyncio.sleep(0)
            rebuilding.cancel()
            await asyncio.sleep(0.01)
            assert not rebuilding.done(), "cancellation detached the committed publication tail"
            assert service._lock.locked()
            assert service._provider_inflight.get(provider) == 1
            release.set()
            outcome = (await asyncio.gather(rebuilding, return_exceptions=True))[0]
            assert isinstance(outcome, asyncio.CancelledError)
            disk_dimensions = [len(row["embedding"]) // 4 for row in service._store.load_chunks()]
            assert disk_dimensions == [3]
            assert service._matrix.shape == (1, 3), (
                "cancelled publication left a stale live matrix", gate_name,
                service._matrix.shape, disk_dimensions,
            )
            assert service._state["ready"] and not service._state["indexing"]
            assert not service._provider_inflight
            query = await service.search("query after cancellation")
            assert "error" not in query, query
        finally:
            release.set()
            if rebuilding:
                await asyncio.gather(rebuilding, return_exceptions=True)
            await service.close()


async def test_cancelled_committed_worker_return_publishes_same_generation():
    await _cancelled_publication("commit_return")


async def test_cancelled_lookup_refresh_drains_and_keeps_committed_matrix_live():
    await _cancelled_publication("lookup_refresh")
