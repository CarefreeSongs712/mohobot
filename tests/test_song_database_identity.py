"""Matcher rows, fingerprints and sync configuration share one physical DB."""
import asyncio
from contextlib import chdir
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as application_main
from mohobot.models.config import GlobalConfig
from mohobot.music_knowledge import pool
from mohobot.music_knowledge.matcher import SongInfoMatcher
from mohobot.music_knowledge.song_database import Song
from plugins.song_sync import Plugin as SongSync


def test_custom_data_directory_is_shared_by_startup_facts_and_sync(tmp_path: Path):
    async def run():
        cfg = GlobalConfig()
        cfg.data_dir = str(tmp_path / "custom-data")
        cfg.plugins_dir = str(tmp_path / "plugins")
        cfg.database.folder = str(tmp_path / "conversation-db")
        cfg.interceptor.keyword_file = str(tmp_path / "keywords.json")
        cfg.music_knowledge = {"build": {"mode": "sync"}, "index_cache": {"enabled": False}}
        cfg.web_panel.enabled = False
        cfg.context_summary_sweep_enabled = False
        config = tmp_path / "global.yaml"
        cfg.save(config)
        app = application_main.MohobotApplication(str(config))
        with patch.object(app, "_maybe_start_review_panel"), patch.object(application_main.LLMService, "_provider_identities", return_value={"chat": None, "vision": None, "emotion": None}), patch.object(application_main.WSServer, "start", new=AsyncMock()), patch.object(application_main.WSServer, "stop", new=AsyncMock()):
            try:
                await app.startup()
                expected = (tmp_path / "custom-data/song_knowledge/knowledge_db.db").resolve()
                assert Path(app._song_matcher._db_path).resolve() == expected
                with patch.object(SongSync, "_data_dir", cfg.data_dir), patch.object(SongSync, "_global_config", return_value=cfg):
                    sync = SongSync()._song_db_cfg()
                assert (Path(sync["db_folder"]) / sync["db_file"]).resolve() == expected
                facts = app._song_info_service.config["song_database"]
                assert (Path(facts["db_folder"]) / facts["db_file"]).resolve() == expected
                assert not (tmp_path / "data/song_knowledge/knowledge_db.db").exists()
            finally:
                await app.shutdown()
                if app._database_manager is not None:
                    app._database_manager._engine.dispose()
                pool.close_all()
                from mohobot.music_knowledge import song_database
                if song_database.engine is not None:
                    song_database.engine.dispose()
    with chdir(tmp_path):
        asyncio.run(run())


def test_matcher_stays_bound_to_its_fingerprinted_database_after_pool_switch(tmp_path: Path):
    first, second = tmp_path / "first", tmp_path / "second"
    pool.ensure_init(str(first), "songs.db")
    with pool.get_session() as db:
        db.add(Song(uuid="first-id", name="first song", safe_name="first song", lyrics="first lyrics"))
        db.commit()
    matcher = SongInfoMatcher(str(first), "songs.db", index_cache={"enabled": False})
    try:
        pool.ensure_init(str(second), "songs.db")
        with pool.get_session() as db:
            db.add(Song(uuid="second-id", name="second song", safe_name="second song", lyrics="second lyrics"))
            db.commit()
        matcher.reload_index()
        assert matcher._snapshot.index == (("first song", "first lyrics"),)
        assert matcher._query_detail("first song")["name"] == "first song"
        assert matcher._find_by_name("first song") == "first song"
        assert matcher._find_name_inside("sing first song please") == "first song"
        assert matcher._snapshot.fingerprint == matcher._safe_fingerprint()
    finally:
        matcher.close()
        pool.close_all()


def test_relative_song_database_is_pinned_before_working_directory_changes(tmp_path: Path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with chdir(first):
        matcher = SongInfoMatcher("songs", "songs.db", index_cache={"enabled": False})
        expected = (first / "songs/songs.db").resolve()
        try:
            with chdir(second):
                assert Path(matcher._db_path).resolve() == expected
                matcher.reload_index()
                assert matcher._snapshot.fingerprint == matcher._safe_fingerprint()
                assert not (second / "songs").exists()
        finally:
            matcher.close()
            pool.close_all()


def test_retired_matcher_releases_its_reopened_engine(tmp_path: Path):
    matcher = SongInfoMatcher(str(tmp_path / "first"), "songs.db", index_cache={"enabled": False})
    with matcher._session_factory() as session:
        engine = session.get_bind()
        session.add(Song(uuid="first-id", name="first song", safe_name="first song", lyrics="lyrics"))
        session.commit()
    try:
        pool.ensure_init(str(tmp_path / "second"), "songs.db")
        assert matcher._query_detail("first song")["name"] == "first song"
        assert matcher.close()
        pool.close_all()
        assert engine.pool.checkedin() == 0, "retired matcher left an idle old-DB connection"
        assert matcher._query_detail("first song") == {}, "closed matcher reopened its retired engine"
        assert engine.pool.checkedin() == 0
    finally:
        matcher.close()
        pool.close_all()
        engine.dispose()


def test_song_factory_leases_drain_sessions_without_closing_other_owners(tmp_path: Path):
    from sqlalchemy import text

    first = pool.acquire_session_factory(str(tmp_path / "first"), "songs.db")
    other = pool.acquire_session_factory(str(tmp_path / "first"), "songs.db")
    with first() as session:
        engine = session.get_bind()
    try:
        pool.ensure_init(str(tmp_path / "second"), "songs.db")
        first.close()
        with other() as session:
            assert session.get_bind() is engine
            assert session.execute(text("SELECT 1")).scalar() == 1
            other.close()
            pool.close_all()
            assert engine in pool._retired
            assert session.execute(text("SELECT 2")).scalar() == 2
        assert engine not in pool._retired
        assert engine not in pool._leases
        assert engine.pool.checkedin() == 0
        try:
            with other():
                raise AssertionError("closed factory admitted another session")
        except RuntimeError as exc:
            assert "closed" in str(exc)
    finally:
        first.close()
        other.close()
        pool.close_all()
