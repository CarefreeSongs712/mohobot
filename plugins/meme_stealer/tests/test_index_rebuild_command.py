"""Rebuild removes missing records without dropping files outside the scan root."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from meme_stealer_core.core.commands.index_rebuild_command import IndexRebuildCommand
from meme_stealer_core.core.db.database_service import DatabaseService
from meme_stealer_core.core.db.index_manager import IndexManager


@pytest.mark.asyncio
async def test_rebuild_prunes_missing_index_and_preserves_existing_external_file(
    tmp_path: Path,
):
    categories = tmp_path / "categories"
    valid = categories / "happy" / "valid.png"
    missing = categories / "happy" / "missing.png"
    external = tmp_path / "imported" / "outside.png"
    valid.parent.mkdir(parents=True)
    external.parent.mkdir(parents=True)
    valid.write_bytes(b"valid")
    external.write_bytes(b"external")

    db = DatabaseService(tmp_path / "emojis.db")
    await db.insert_batch([
        {"path": str(valid), "hash": hashlib.sha256(b"valid").hexdigest(), "category": "happy", "created_at": 1},
        {"path": str(missing), "hash": hashlib.sha256(b"missing").hexdigest(), "category": "happy", "created_at": 2},
        {"path": str(external), "hash": hashlib.sha256(b"external").hexdigest(), "category": "happy", "created_at": 3},
    ])
    plugin = SimpleNamespace(
        db_service=db,
        base_dir=tmp_path,
        cache_dir=None,
        categories_dir=categories,
        plugin_config=SimpleNamespace(categories_dir=categories, max_reg_num=100),
    )
    plugin.index_manager = IndexManager(plugin)
    event = SimpleNamespace(plain_result=lambda text: text)

    messages = [
        message async for message in IndexRebuildCommand(plugin).rebuild_index(event)
    ]
    assert messages[-1].startswith("✅")
    assert "重建后索引/文件: 2 个" in messages[-1]
    assert db.get_emoji(str(valid)) is not None
    assert db.get_emoji(str(missing)) is None
    assert db.get_emoji(str(external)) is not None


@pytest.mark.asyncio
async def test_rebuild_has_constant_full_gallery_reads(tmp_path, monkeypatch):
    from contextlib import contextmanager

    categories = tmp_path / "categories"
    (categories / "happy").mkdir(parents=True)
    for number in range(12):
        (categories / "happy" / f"{number}.png").write_bytes(f"image-{number}".encode())
    db = DatabaseService(tmp_path / "emoji.db")
    plugin = SimpleNamespace(
        db_service=db, base_dir=tmp_path, cache_dir=None, categories_dir=categories,
        plugin_config=SimpleNamespace(categories_dir=categories, max_reg_num=100),
    )
    plugin.index_manager = IndexManager(plugin)
    queries = []
    connect = db._get_connection

    @contextmanager
    def traced():
        with connect() as conn:
            conn.set_trace_callback(queries.append)
            yield conn

    monkeypatch.setattr(db, "_get_connection", traced)
    event = SimpleNamespace(plain_result=lambda text: text)
    messages = [x async for x in IndexRebuildCommand(plugin).rebuild_index(event)]
    assert messages[-1].startswith("✅"), messages
    full_scans = [q for q in queries if q.strip().upper() == "SELECT * FROM EMOJI"]
    assert len(full_scans) <= 5, f"rebuild rescanned the gallery per image: {len(full_scans)}"


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_rebuild_refresh_failure_preserves_healthy_vector(tmp_path, raises):
    from meme_stealer_core.core.db.index_manager import refresh_search_entry

    db = DatabaseService(tmp_path / "emoji.db")
    path = str(tmp_path / "same.png")
    await db.insert_batch([{"path": path, "hash": "a" * 64, "desc": "healthy"}])
    db.upsert_embedding(path, b"old-vector", dim=2, model_sig="stable")

    class Embedding:
        async def delete_by_path(self, target):
            db.delete_embedding(target)

        async def insert_emoji(self, target, entry):
            if raises:
                raise RuntimeError("temporary provider failure")
            return False

    plugin = SimpleNamespace(db_service=db, meme_selector=SimpleNamespace(
        _invalidate_bm25_index=lambda: None,
        _smart_select_service=SimpleNamespace(
            _invalidate_embedding_index=lambda: None, _embedding_service=Embedding())))
    before = db.load_embeddings_by_sig("stable")
    await refresh_search_entry(plugin, path)
    assert db.load_embeddings_by_sig("stable") == before
