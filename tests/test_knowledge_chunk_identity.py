"""Chunk identities and durable generations must describe the same complete rows."""

import hashlib
import os
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.knowledge.chunker import Chunk, _make_chunk_id, chunk_markdown
from mohobot.knowledge.index_store import KnowledgeIndexStore
from mohobot.knowledge.service import KnowledgeService
from mohobot.models.config import KnowledgeConfig


class _Embedding:
    model = "chunk-id-model"
    base_url = "https://chunk-id.invalid/v1"

    def __init__(self):
        self.inputs = []
        self.fail = False

    async def embed(self, texts):
        self.inputs.extend(texts)
        if self.fail:
            raise RuntimeError("injected embedding failure")
        return [[1.0, 0.0] for _ in texts]

    async def close(self):
        pass


def _row(chunk_id, text="content"):
    return {"chunk_id": chunk_id, "title": "title", "text": text,
            "embedding": np.asarray([1.0, 0.0], dtype=np.float32).tobytes()}


def _snapshot(store):
    return (store.load_chunks(), store.list_file_states(),
            store._conn.execute("SELECT * FROM meta ORDER BY key").fetchall(),
            store._conn.execute("SELECT * FROM files ORDER BY path").fetchall())


@contextmanager
def _ambiguous_sources(root):
    """Use real POSIX pipe names; emulate only scan's logical path on Windows."""
    import mohobot.knowledge.service as service_module

    source = root / "source"
    source.mkdir()
    (source / "a.md").write_text("# x.md|Y\nfirst body\n", encoding="utf-8")
    second_name = "a.md|x.md" if os.name != "nt" else "portable-second.md"
    second = source / second_name
    second.write_text("# Y\nsecond body\n", encoding="utf-8")
    original_scan = service_module.scan_source_dir

    def scan(path):
        return [("a.md|x.md" if rel == second_name else rel, absolute, mtime, size)
                for rel, absolute, mtime, size in original_scan(path)]

    config = KnowledgeConfig(source_dir=str(source), index_dir=str(root / "index.sqlite"))
    with patch.object(service_module, "scan_source_dir", scan):
        yield config, source


def _assert_consistent(service, expected):
    rows = service._store.load_chunks()
    durable = {(row["chunk_id"], row["source"], row["title"], row["text"]) for row in rows}
    live = {(row["chunk_id"], row["source"], row["title"], row["text"])
            for row in service._chunks}
    assert len(rows) == len(durable) == len(service._chunks) == expected
    assert durable == live
    assert service._matrix.shape == (expected, 2)
    assert service._state["last_stats"]["chunks"] == expected
    assert all(np.allclose(vector, [1.0, 0.0]) for vector in service._matrix)
    assert service._state["ready"]
    return durable


def test_chunk_ids_encode_source_title_sequence_without_delimiter_ambiguity():
    identities = [("a.md", "x.md|Y", 0), ("a.md|x.md", "Y", 0),
                  ("a.md", "Y|0", 1), ("a.md|Y", "0", 1),
                  ("路径/条目.md", '标题["\\|]\n', 12),
                  ("路径/条目.md", '标题["\\|]\n', 2)]
    actual = [_make_chunk_id(*identity) for identity in identities]
    assert len(set(actual)) == len(identities), actual
    assert actual == [_make_chunk_id(*identity) for identity in identities]
    with tempfile.TemporaryDirectory() as td:
        first, second = Path(td) / "first.md", Path(td) / "second.md"
        first.write_text("# x.md|Y\nfirst body\n", encoding="utf-8")
        second.write_text("# Y\nsecond body\n", encoding="utf-8")
        assert chunk_markdown(first, "a.md")[0].chunk_id != chunk_markdown(
            second, "a.md|x.md")[0].chunk_id


def test_store_rejects_cross_source_collision_and_rolls_back_full_generation():
    with tempfile.TemporaryDirectory() as td:
        store = KnowledgeIndexStore(Path(td) / "index.sqlite")
        store.open()
        try:
            store.replace_generation([("a.md", 1.0, 1, [_row("shared")])], [],
                                     "old-model", "old-fingerprint", "old-time")
            before = _snapshot(store)
            try:
                store.replace_generation([
                    ("c.md", 2.0, 2, [_row("fresh")]),
                    ("b.md", 2.0, 2, [_row("shared", "wrong source")]),
                ], [], "new-model", "new-fingerprint", "new-time")
            except (sqlite3.IntegrityError, ValueError):
                pass
            else:
                raise AssertionError("cross-source ID silently overwrote retained row")
            assert _snapshot(store) == before
        finally:
            store.close()


def test_store_rejects_duplicate_rows_in_one_replacement_and_restores_old_file():
    with tempfile.TemporaryDirectory() as td:
        store = KnowledgeIndexStore(Path(td) / "index.sqlite")
        store.open()
        try:
            store.replace_file("a.md", 1.0, 1, [_row("old")], "model", "old-time")
            before = _snapshot(store)
            for same_source in (True, False):
                replacements = [("a.md", 2.0, 2, [_row("duplicate", "first")])]
                if same_source:
                    replacements[0][3].append(_row("duplicate", "second"))
                else:
                    replacements.append(("b.md", 2.0, 2, [_row("duplicate", "second")]))
                try:
                    store.replace_generation(replacements, [], "model", "fingerprint", "new-time")
                except (sqlite3.IntegrityError, ValueError):
                    pass
                else:
                    raise AssertionError("duplicate ID was silently collapsed")
                assert _snapshot(store) == before
        finally:
            store.close()


def test_single_file_replacement_rejects_foreign_and_invalid_ids_then_retries():
    with tempfile.TemporaryDirectory() as td:
        store = KnowledgeIndexStore(Path(td) / "index.sqlite")
        store.open()
        try:
            store.replace_file("a.md", 1.0, 1, [_row("owned")], "model", "old-time")
            store.replace_file("b.md", 1.0, 1, [_row("original-b")], "model", "old-time")
            before = _snapshot(store)
            for chunk_id in ("owned", "", None, 42):
                try:
                    store.replace_file("b.md", 2.0, 2, [_row(chunk_id)], "model", "bad-time")
                except (sqlite3.IntegrityError, ValueError):
                    pass
                else:
                    raise AssertionError(f"invalid/foreign ID accepted: {chunk_id!r}")
                assert _snapshot(store) == before
            store.replace_file("b.md", 3.0, 3, [_row("original-b", "new b")], "model", "retry")
            assert {(r["source"], r["text"]) for r in store.load_chunks()} == {
                ("a.md", "content"), ("b.md", "new b")}
        finally:
            store.close()


def test_store_generation_can_move_ids_between_replaced_or_removed_sources():
    with tempfile.TemporaryDirectory() as td:
        store = KnowledgeIndexStore(Path(td) / "index.sqlite")
        store.open()
        try:
            store.replace_generation([
                ("a.md", 1.0, 1, [_row("id-a", "a")]),
                ("b.md", 1.0, 1, [_row("id-b", "b")]),
            ], [], "model", "fingerprint", "old-time")
            store.replace_generation([
                ("a.md", 2.0, 2, [_row("id-b", "new a")]),
                ("b.md", 2.0, 2, [_row("id-a", "new b")]),
            ], [], "model", "fingerprint", "new-time")
            assert {(r["source"], r["chunk_id"], r["text"]) for r in store.load_chunks()} == {
                ("a.md", "id-b", "new a"), ("b.md", "id-a", "new b")}
            store.replace_generation([("a.md", 3.0, 3, [_row("id-a", "moved")])],
                                     ["b.md"], "model", "fingerprint", "last-time")
            assert [(r["source"], r["chunk_id"], r["text"]) for r in store.load_chunks()] == [
                ("a.md", "id-a", "moved")]
        finally:
            store.close()


async def test_ambiguous_source_titles_stay_complete_across_force_incremental_and_restart():
    with tempfile.TemporaryDirectory() as td:
        with _ambiguous_sources(Path(td)) as (config, source):
            provider = _Embedding()
            service = KnowledgeService(config, embedding_provider=provider)
            await service.startup()
            try:
                initial = await service.reindex()
                assert "error" not in initial, initial
                expected = _assert_consistent(service, 2)
                assert {r[1] for r in expected} == {"a.md", "a.md|x.md"}
                assert {r[3] for r in expected} == {"first body", "second body"}
                assert len(provider.inputs) == 2
                repeat = await service.reindex()
                assert repeat["reembedded_files"] == 0
                assert _assert_consistent(service, 2) == expected
                force = await service.reindex(force=True)
                assert force["reembedded_files"] == 2
                assert _assert_consistent(service, 2) == expected
                (source / "c.md").write_text("# c\nthird body\n", encoding="utf-8")
                increment = await service.reindex()
                assert increment["reembedded_files"] == 1
                expected = _assert_consistent(service, 3)
                result = await service.search("body", top_n=3)
                assert {r["source"] for r in result["results"]} == {"a.md", "a.md|x.md", "c.md"}
            finally:
                await service.close()
            reopened = KnowledgeService(config, embedding_provider=_Embedding())
            await reopened.startup()
            try:
                assert (await reopened.reindex())["reembedded_files"] == 0
                assert _assert_consistent(reopened, 3) == expected
            finally:
                await reopened.close()


async def test_collision_with_retained_row_is_rejected_before_publication_and_can_retry():
    import mohobot.knowledge.service as service_module

    with tempfile.TemporaryDirectory() as td:
        with _ambiguous_sources(Path(td)) as (config, source):
            service = KnowledgeService(config, embedding_provider=_Embedding())
            await service.startup()
            try:
                assert "error" not in await service.reindex()
                before = _snapshot(service._store)
                chunks, matrix = service._chunks, service._matrix
                retained_id = next(r["chunk_id"] for r in chunks if r["source"] == "a.md")
                (source / "c.md").write_text("# c\nthird body\n", encoding="utf-8")
                original_chunk_file = service_module.chunk_file

                def collide(path, rel_path):
                    rows = original_chunk_file(path, rel_path)
                    if rel_path == "c.md":
                        return [Chunk(retained_id, c.source, c.title, c.text) for c in rows]
                    return rows

                with patch.object(service_module, "chunk_file", collide), patch.object(
                    service._store, "replace_generation", wraps=service._store.replace_generation,
                ) as publish:
                    failed = await service.reindex()
                assert "error" in failed, failed
                publish.assert_not_called()
                assert _snapshot(service._store) == before
                assert service._chunks is chunks and service._matrix is matrix
                assert "error" not in await service.reindex()
                _assert_consistent(service, 3)
            finally:
                await service.close()


async def test_legacy_collapsed_index_upgrades_on_normal_retry_without_changing_sources():
    with tempfile.TemporaryDirectory() as td:
        with _ambiguous_sources(Path(td)) as (config, _):
            service = KnowledgeService(config, embedding_provider=_Embedding())
            await service.startup()
            try:
                assert "error" not in await service.reindex()
                store = service._store
                old_id = hashlib.sha1(b"a.md|x.md|Y|0").hexdigest()[:16]
                store._conn.execute("DELETE FROM chunks WHERE source = 'a.md'")
                store._conn.execute("UPDATE chunks SET chunk_id = ?", (old_id,))
                store._conn.execute("DELETE FROM meta WHERE key = 'chunk_id_protocol'")
                store._conn.commit()
                before = _snapshot(store)
            finally:
                await service.close()
            provider = _Embedding()
            provider.fail = True
            reopened = KnowledgeService(config, embedding_provider=provider)
            await reopened.startup()
            try:
                failed = await reopened.reindex()
                assert "injected embedding failure" in failed.get("error", ""), failed
                assert _snapshot(reopened._store) == before
                assert reopened._store.get_meta("chunk_id_protocol") is None
                provider.fail = False
                provider.inputs.clear()
                retried = await reopened.reindex()
                assert retried["reembedded_files"] == 2, retried
                assert len(provider.inputs) == 2
                expected = _assert_consistent(reopened, 2)
                assert all(row[0] != old_id for row in expected)
                assert reopened._store.get_meta("chunk_id_protocol") is not None
                assert (await reopened.reindex())["reembedded_files"] == 0
            finally:
                await reopened.close()
