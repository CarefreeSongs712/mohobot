"""Application retains a retiring song builder until it can safely replace it."""

import asyncio
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as application_main
from mohobot.models.config import GlobalConfig

MohobotApplication = application_main.MohobotApplication


class _AfterSongSetup(Exception):
    """Stop real startup immediately after the song assembly boundary."""


def _startup_patches(tmp_path, factory, service=None, *, enabled=True):
    cfg = GlobalConfig()
    cfg.data_dir = str(tmp_path / "data")
    cfg.plugins_dir = str(tmp_path / "plugins")
    cfg.music_knowledge = {"enabled": enabled}
    stack = ExitStack()
    # Plugin tests may replace sys.modules["main"]; patch the captured application.
    stack.enter_context(patch.object(application_main.GlobalConfig, "load", return_value=cfg))
    stack.enter_context(patch.object(application_main.MarketJournal, "recover", new=AsyncMock()))
    stack.enter_context(patch.object(application_main, "BotManager"))
    stack.enter_context(patch.object(application_main, "ContextManager"))
    stack.enter_context(patch.object(application_main, "PersonaService", return_value=SimpleNamespace(startup=AsyncMock())))
    stack.enter_context(patch.object(application_main, "UsageRecorder", return_value=SimpleNamespace(close=AsyncMock())))
    stack.enter_context(patch.object(application_main, "ImageCache", side_effect=_AfterSongSetup))
    stack.enter_context(patch("mohobot.music_knowledge.SongInfoMatcher", factory))
    stack.enter_context(patch("mohobot.music_knowledge.SongInfoService", service or Mock()))
    return stack, cfg


async def _start_through_song_setup(app):
    try:
        await app.startup()
    except _AfterSongSetup:
        return
    raise AssertionError("startup must reach the image-cache boundary")


def _matcher():
    return SimpleNamespace(
        close=Mock(return_value=True), index_source="cache", song_count=lambda: 0,
    )


def test_startup_patches_keep_application_target_after_plugin_rebind(tmp_path: Path) -> None:
    """Replacing the generic plugin module alias must not redirect startup mocks."""
    plugin_main = SimpleNamespace()
    factory = Mock(return_value=_matcher())
    app = MohobotApplication()
    with patch.dict(sys.modules, {"main": plugin_main}):
        stack, _ = _startup_patches(tmp_path, factory)
        with stack:
            asyncio.run(_start_through_song_setup(app))
        assert sys.modules["main"] is plugin_main
    assert app._song_matcher is factory.return_value
    factory.assert_called_once()


def test_startup_keeps_blocked_song_builder_until_thread_exits(tmp_path: Path) -> None:
    async def run():
        release = threading.Event()
        entered = threading.Event()

        def build():
            entered.set()
            release.wait(5)

        builder = threading.Thread(target=build)
        builder.start()
        assert entered.wait(1)
        old = _matcher()

        def close(timeout):
            assert timeout == 5.0
            builder.join(0)
            return not builder.is_alive()

        old.close.side_effect = close
        new = _matcher()
        factory = Mock(return_value=new)
        app = MohobotApplication()
        app._song_matcher = old
        stack, _ = _startup_patches(tmp_path, factory)
        try:
            with stack:
                for _ in range(2):
                    await _start_through_song_setup(app)
                    owner = getattr(app, "_retiring_song_matcher", None) or app._song_matcher
                    assert owner is old, "unfinished builder lost its application owner"
                    assert app._song_matcher is None
                    assert app._retiring_song_matcher is old
                    assert app._song_info_service is None
                    factory.assert_not_called()
                release.set()
                builder.join(1)
                assert not builder.is_alive()
                await _start_through_song_setup(app)
                assert app._song_matcher is new
                assert app._retiring_song_matcher is None
                assert old.close.call_count == 3
                factory.assert_called_once()
        finally:
            release.set()
            builder.join(1)

    asyncio.run(run())


def test_interrupted_song_close_keeps_builder_for_startup_retry(tmp_path: Path) -> None:
    async def run():
        old = _matcher()
        old.close.side_effect = [asyncio.CancelledError(), True]
        factory = Mock(return_value=_matcher())
        app = MohobotApplication()
        app._song_matcher = old
        stack, _ = _startup_patches(tmp_path, factory)
        with stack:
            try:
                await app.startup()
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("interrupted close must propagate cancellation")
            assert app._song_matcher is None
            assert app._retiring_song_matcher is old
            factory.assert_not_called()
            await _start_through_song_setup(app)
            assert app._retiring_song_matcher is None
            assert app._song_matcher is factory.return_value
            factory.assert_called_once()

    asyncio.run(run())


def test_startup_keeps_failed_close_while_music_is_disabled(tmp_path: Path) -> None:
    async def run():
        old = _matcher()
        old.close.side_effect = [RuntimeError("synthetic close failure"), False, True]
        factory = Mock(return_value=_matcher())
        app = MohobotApplication()
        app._song_matcher = old
        stack, cfg = _startup_patches(tmp_path, factory, enabled=False)
        with stack:
            for _ in range(2):
                await _start_through_song_setup(app)
                assert app._song_matcher is None
                assert app._retiring_song_matcher is old
                factory.assert_not_called()
            cfg.music_knowledge["enabled"] = True
            await _start_through_song_setup(app)
            assert app._retiring_song_matcher is None
            assert app._song_matcher is factory.return_value
            factory.assert_called_once()

    asyncio.run(run())


def test_failed_song_service_setup_retains_new_builder_for_retry(tmp_path: Path) -> None:
    async def run():
        old, new = _matcher(), _matcher()
        old.close.side_effect = [False, False, True]
        factory = Mock(side_effect=[old, new])
        service = Mock(side_effect=[RuntimeError("synthetic service setup failure"), object()])
        app = MohobotApplication()
        stack, _ = _startup_patches(tmp_path, factory, service)
        with stack:
            for _ in range(2):
                await _start_through_song_setup(app)
                assert app._song_matcher is None
                assert app._retiring_song_matcher is old
                assert factory.call_count == 1
            await _start_through_song_setup(app)
            assert app._song_matcher is new
            assert app._retiring_song_matcher is None
            assert factory.call_count == 2
            assert service.call_count == 2

    asyncio.run(run())


def test_shutdown_and_restart_retry_same_song_builder(tmp_path: Path) -> None:
    async def run():
        old, new = _matcher(), _matcher()
        old.close.side_effect = [False, RuntimeError("synthetic close failure"), False, True]
        app = MohobotApplication()
        app._song_matcher = old
        app._emotion_manager = None
        factory = Mock(return_value=new)
        stack, _ = _startup_patches(tmp_path, factory)
        with stack:
            await app.shutdown()
            assert app._song_matcher is None
            assert app._retiring_song_matcher is old
            await app.shutdown()
            assert app._retiring_song_matcher is old
            await _start_through_song_setup(app)
            assert app._retiring_song_matcher is old
            factory.assert_not_called()
            try:
                await app.restart()
            except _AfterSongSetup:
                pass
            else:
                raise AssertionError("restart must reach the startup boundary")
            assert app._song_matcher is new
            assert app._retiring_song_matcher is None
            assert old.close.call_count == 4
            factory.assert_called_once()
            await app.shutdown()
            await app.shutdown()
            assert app._retiring_song_matcher is None
            new.close.assert_called_once_with(timeout=5.0)

    asyncio.run(run())
