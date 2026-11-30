"""A failed endpoint switch must not publish half of a knowledge generation."""
import asyncio
import sys
import tempfile
import threading
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mohobot.knowledge.service import KnowledgeService
from mohobot.models.config import KnowledgeConfig


class _Embedding:
    model = "shared-model"

    def __init__(self, endpoint, vector):
        self.base_url = endpoint
        self.vector = vector

    async def embed(self, texts):
        return [self.vector for _ in texts]

    async def close(self):
        pass


async def test_failed_endpoint_rebuild_preserves_one_durable_generation():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        for name in ("a", "b"):
            (source / f"{name}.md").write_text(f"# {name}\ncontent {name}\n", encoding="utf-8")
        cfg = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
        a = _Embedding("https://a.invalid/v1", [1.0, 0.0])
        svc = KnowledgeService(cfg, embedding_provider=a)
        await svc.startup()
        try:
            assert "error" not in await svc.reindex()
            store = svc._store
            initial = store.load_chunks()
            fingerprint = store.get_meta("embedding_fingerprint")
            store._conn.execute("CREATE TRIGGER fail_b BEFORE INSERT ON chunks "
                                "WHEN NEW.source = 'b.md' BEGIN "
                                "SELECT RAISE(ABORT, 'second-file-fault'); END")
            store._conn.commit()
            svc._embedding = _Embedding("https://b.invalid/v1", [0.0, 1.0])
            failed = await svc.reindex()
            assert "second-file-fault" in failed.get("error", ""), failed
            # A single identity must describe every persisted row after failure.
            assert store.load_chunks() == initial
            assert store.get_meta("embedding_fingerprint") == fingerprint
            store._conn.execute("DROP TRIGGER fail_b")
            store._conn.commit()
            svc._embedding = a
            assert "error" not in await svc.reindex()
            assert np.allclose(svc._matrix, [[1.0, 0.0], [1.0, 0.0]])
        finally:
            await svc.close()
        # A fresh process/service must not bless a persisted mixed space either.
        reopened = KnowledgeService(cfg, embedding_provider=a)
        await reopened.startup()
        try:
            assert "error" not in await reopened.reindex()
            assert np.allclose(reopened._matrix, [[1.0, 0.0], [1.0, 0.0]])
        finally:
            await reopened.close()


async def test_cancelled_generation_drains_commit_before_next_reindex():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        for name in ("a", "b"):
            (source / f"{name}.md").write_text(f"# {name}\ncontent\n", encoding="utf-8")
        cfg = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
        a = _Embedding("https://a.invalid/v1", [1.0, 0.0])
        b = _Embedding("https://b.invalid/v1", [0.0, 1.0])
        svc = KnowledgeService(cfg, embedding_provider=a)
        await svc.startup()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        first = second = None
        try:
            assert "error" not in await svc.reindex()

            def gate():
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise RuntimeError("commit gate not released")
                return 0

            svc._store._conn.create_function("commit_gate", 0, gate)
            svc._store._conn.execute(
                "CREATE TRIGGER block_commit BEFORE INSERT ON chunks "
                "WHEN NEW.source = 'a.md' BEGIN SELECT commit_gate(); END")
            svc._store._conn.commit()
            svc._embedding = b
            first = asyncio.create_task(svc.reindex())
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            await asyncio.sleep(0)
            first.cancel()
            svc._embedding = a
            second = asyncio.create_task(svc.reindex())
            await asyncio.sleep(0.03)
            assert not first.done() and not second.done()
            assert svc._lock.locked() and svc._provider_inflight.get(b) == 1
            release.set()
            outcome = await asyncio.gather(first, return_exceptions=True)
            assert isinstance(outcome[0], asyncio.CancelledError)
            assert "error" not in await asyncio.wait_for(second, 2)
            assert np.allclose(svc._matrix, [[1.0, 0.0], [1.0, 0.0]])
            assert svc._store.get_meta("embedding_fingerprint") == "shared-model@https://a.invalid/v1"
            assert not svc._provider_inflight
        finally:
            release.set()
            await asyncio.gather(*(t for t in (first, second) if t is not None), return_exceptions=True)
            await svc.close()


async def test_generation_metadata_failure_rolls_back_rows_and_identity():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        (source / "a.md").write_text("# a\ncontent\n", encoding="utf-8")
        cfg = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
        a = _Embedding("https://a.invalid/v1", [1.0, 0.0])
        svc = KnowledgeService(cfg, embedding_provider=a)
        await svc.startup()
        try:
            assert "error" not in await svc.reindex()
            old = svc._store.load_chunks()
            old_identity = svc._store.get_meta("embedding_fingerprint")
            svc._store._conn.execute(
                "CREATE TRIGGER fail_identity BEFORE UPDATE ON meta "
                "WHEN NEW.key = 'embedding_fingerprint' "
                "BEGIN SELECT RAISE(ABORT, 'identity-fault'); END")
            svc._store._conn.commit()
            svc._embedding = _Embedding("https://b.invalid/v1", [0.0, 1.0])
            result = await svc.reindex()
            assert "identity-fault" in result.get("error", "")
            assert svc._store.load_chunks() == old
            assert svc._store.get_meta("embedding_fingerprint") == old_identity
        finally:
            await svc.close()


async def test_old_generation_protocol_rebuilds_possible_mixed_space_after_restart():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "source"
        source.mkdir()
        for name in ("a", "b"):
            (source / f"{name}.md").write_text(f"# {name}\ncontent\n", encoding="utf-8")
        cfg = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
        a = _Embedding("https://a.invalid/v1", [1.0, 0.0])
        svc = KnowledgeService(cfg, embedding_provider=a)
        await svc.startup()
        try:
            assert "error" not in await svc.reindex()
            # Reproduce the old protocol's interrupted B switch: rows partly B,
            # A fingerprint/file mtimes still appear complete, no atomic marker.
            svc._store._conn.execute(
                "UPDATE chunks SET embedding = ? WHERE source = 'a.md'",
                (np.asarray([0.0, 1.0], dtype=np.float32).tobytes(),))
            svc._store._conn.execute(
                "DELETE FROM meta WHERE key = 'embedding_generation_protocol'")
            svc._store._conn.commit()
        finally:
            await svc.close()
        reopened = KnowledgeService(cfg, embedding_provider=a)
        await reopened.startup()
        try:
            result = await reopened.reindex()
            assert result["reembedded_files"] == 2
            assert np.allclose(reopened._matrix, [[1.0, 0.0], [1.0, 0.0]])
            assert reopened._store.get_meta("embedding_generation_protocol") == "atomic-v1"
        finally:
            await reopened.close()
