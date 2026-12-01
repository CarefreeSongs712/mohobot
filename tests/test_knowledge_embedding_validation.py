"""Malformed embeddings must fail before publishing a durable generation."""

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.knowledge.providers import EmbeddingProvider, embed_in_batches
from mohobot.knowledge.service import KnowledgeService
from mohobot.models.config import KnowledgeConfig


class _Embedding:
    model = "validation-model"
    base_url = "https://embedding.invalid/v1"

    def __init__(self):
        self.response = None

    async def embed(self, texts):
        if self.response is not None:
            return self.response(texts)
        return [[1.0, 0.0] for _ in texts]

    async def close(self):
        pass


def _service(root):
    source = root / "source"
    source.mkdir()
    for name in ("a", "b"):
        (source / f"{name}.md").write_text(f"# {name}\ncontent {name}\n", encoding="utf-8")
    config = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
    provider = _Embedding()
    return KnowledgeService(config, embedding_provider=provider), provider, source


async def test_initial_mixed_dimensions_do_not_poison_normal_retry():
    with tempfile.TemporaryDirectory() as td:
        service, provider, _ = _service(Path(td))
        await service.startup()
        try:
            provider.response = lambda _: [[1.0, 0.0], [0.0, 1.0, 0.0]]
            failed = await service.reindex()
            assert "error" in failed, failed
            assert service._store.load_chunks() == []
            assert service._store.list_file_states() == {}
            assert service._store.get_meta("embedding_fingerprint") is None
            provider.response = None
            retried = await service.reindex()
            assert "error" not in retried, retried
            assert retried["reembedded_files"] == 2
            assert service._matrix.shape == (2, 2)
        finally:
            await service.close()


async def test_incremental_dimension_mismatch_preserves_old_generation_and_retry():
    with tempfile.TemporaryDirectory() as td:
        service, provider, source = _service(Path(td))
        await service.startup()
        try:
            assert "error" not in await service.reindex()
            before = service._store.load_chunks()
            states = service._store.list_file_states()
            fingerprint = service._store.get_meta("embedding_fingerprint")
            matrix = service._matrix.copy()
            (source / "a.md").write_text("# a\nchanged and longer content\n", encoding="utf-8")
            provider.response = lambda texts: [[0.0, 1.0, 0.0] for _ in texts]
            failed = await service.reindex()
            assert "error" in failed, failed
            assert service._store.load_chunks() == before
            assert service._store.list_file_states() == states
            assert service._store.get_meta("embedding_fingerprint") == fingerprint
            assert np.array_equal(service._matrix, matrix)
            provider.response = None
            assert "error" not in await service.search("still searchable")
            retried = await service.reindex()
            assert "error" not in retried, retried
            assert retried["reembedded_files"] == 1
        finally:
            await service.close()


async def test_malformed_generation_never_replaces_good_durable_rows():
    invalid = ([], [[1.0, 0.0]], [float("nan"), 0.0], [float("inf"), 0.0],
               [True, False], [True, 0.0], ["1", "0"], [1e100, 0.0])
    with tempfile.TemporaryDirectory() as td:
        service, provider, _ = _service(Path(td))
        await service.startup()
        try:
            assert "error" not in await service.reindex()
            before = service._store.load_chunks()
            states = service._store.list_file_states()
            for vector in invalid:
                provider.response = lambda texts, vector=vector: [vector for _ in texts]
                failed = await service.reindex(force=True)
                assert "error" in failed, (vector, failed)
                assert service._store.load_chunks() == before, vector
                assert service._store.list_file_states() == states, vector
                assert service._matrix.shape == (2, 2)
            provider.response = None
            assert "error" not in await service.reindex()
        finally:
            await service.close()


async def test_incomplete_injected_provider_result_does_not_publish_partial_files():
    with tempfile.TemporaryDirectory() as td:
        service, provider, _ = _service(Path(td))
        await service.startup()
        try:
            for response in ([[1.0, 0.0]], [[1.0, 0.0]] * 3):
                provider.response = lambda _, response=response: response
                failed = await service.reindex()
                assert "error" in failed, failed
                assert service._store.load_chunks() == []
                assert service._store.list_file_states() == {}
        finally:
            await service.close()


async def test_native_provider_validates_shape_and_dimensions_across_sdk_batches():
    class _Client:
        def __init__(self, vector):
            self.calls = 0
            self.vector = vector
            self.embeddings = self
            self.with_raw_response = self

        async def create(self, *, model, input, encoding_format):
            assert encoding_format == "float"
            self.calls += 1
            vector = [1.0, 0.0] if self.calls == 1 else self.vector
            payload = {"data": [{"index": i, "embedding": vector}
                                for i in range(len(input))]}
            return SimpleNamespace(http_response=SimpleNamespace(json=lambda: payload))

    for invalid in ([1.0, 0.0, 0.0], [], [[1.0, 0.0]], [float("nan"), 0.0],
                    [float("inf"), 0.0], [True, False], [True, 0.0],
                    ["1", "0"], [1e100, 0.0]):
        provider = EmbeddingProvider.__new__(EmbeddingProvider)
        provider.model = "fake-model"
        provider._client = _Client(invalid)
        try:
            await provider.embed(["text"] * 17)
        except (RuntimeError, ValueError):
            pass
        else:
            raise AssertionError(f"provider accepted malformed embedding: {invalid}")


async def test_large_batch_wrapper_rejects_cross_batch_dimension_change():
    class _Changing(_Embedding):
        async def embed(self, texts):
            return [[1.0] * (2 if texts[0] == "a" else 3) for _ in texts]

    try:
        await embed_in_batches(_Changing(), ["a"] * 64 + ["b"])
    except (RuntimeError, ValueError):
        pass
    else:
        raise AssertionError("large batches returned mixed dimensions")


async def test_complete_rebuild_can_change_dimension_without_retained_rows():
    with tempfile.TemporaryDirectory() as td:
        service, provider, _ = _service(Path(td))
        await service.startup()
        try:
            assert "error" not in await service.reindex()
            provider.response = lambda texts: [[0.0, 1.0, 0.0] for _ in texts]
            rebuilt = await service.reindex(force=True)
            assert "error" not in rebuilt, rebuilt
            assert service._matrix.shape == (2, 3)
        finally:
            await service.close()
