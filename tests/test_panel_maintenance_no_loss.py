"""Release #201 regressions: online snapshots must not discard accepted writes."""

import asyncio
import io
import json
import sqlite3
import sys
import tempfile
import threading
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_panel_context_consistency import _backup, _build_panel, _client, _login, _restore, _zip_bytes
from mohobot.context_manager import ContextManager
from mohobot.services.history_barrier import HistoryBarrier


async def _until(predicate):
    async with asyncio.timeout(8):
        while not predicate():
            await asyncio.sleep(0.005)


def _private(mid):
    return {
        "time": 1700000000, "self_id": 111, "post_type": "message",
        "message_type": "private", "sub_type": "friend", "message_id": mid,
        "user_id": 1001, "message": [{"type": "text", "data": {"text": mid}}],
        "raw_message": mid, "font": 0,
        "sender": {"user_id": 1001, "nickname": "synthetic"},
    }


async def test_online_backup_keeps_inbound_and_outbound_while_waiting_for_contexts():
    from mohobot.message_handler import MessageHandler
    from mohobot.models.onebot import PrivateMessageEvent
    from mohobot.ws_server import WSServer

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        context = ContextManager(str(root / "data"))
        barrier = HistoryBarrier()
        panel, data = _build_panel(root, context_manager=context, history_barrier=barrier)
        handler = MessageHandler(None, context, None, None, data_dir=str(data))
        handler.set_history_barrier(barrier)
        ws = WSServer(SimpleNamespace(get=lambda _bot: None), host="127.0.0.1", port=0, data_dir=str(data))
        ws.set_history_barrier(barrier)
        processed = []

        async def downstream(_bot, _event, raw):
            processed.append(raw["message_id"])

        handler._handle_message = downstream
        path = data / "history/bot_001/private/1001.jsonl"
        task = None
        try:
            await handler.handle_event("bot_001", PrivateMessageEvent.from_dict(_private("before")), _private("before"))
            async with _client(panel) as client:
                auth = await _login(client)
                await context.maintenance_lock.acquire()
                try:
                    task = asyncio.create_task(_backup(client, auth, ["history", "contexts"]))
                    await _until(lambda: panel._data_maintenance_lock.locked())
                    await asyncio.sleep(0.05)
                    await handler.handle_event("bot_001", PrivateMessageEvent.from_dict(_private("during-in")), _private("during-in"))
                    await ws._write_archive_line(
                        "bot_001", "private", 1001, "during-out",
                        [{"type": "text", "data": {"text": "out"}}], "llm")
                finally:
                    context.maintenance_lock.release()
                content = await asyncio.wait_for(task, 8)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            ids = [str(row["message_id"]) for row in rows]
            assert processed == ["before", "during-in"]
            assert ids == ["before", "during-in", "during-out"], ids
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                captured = archive.read("history/bot_001/private/1001.jsonl")
                assert captured.endswith(b"\n")
                assert all(isinstance(json.loads(line), dict) for line in captured.splitlines())
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await handler.close_history_writers()
            await ws.close_archive_writers()
            await panel.stop()


def _contents(path):
    with closing(sqlite3.connect(path)) as db:
        return [row[0] for row in db.execute("SELECT content FROM conversations ORDER BY rowid")]


async def test_failed_restore_does_not_erase_concurrent_database_manager_commit():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database
    from mohobot.db import sqlite_snapshot

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        live, payload = root / "db/live.sqlite", root / "payload.sqlite"
        manager = DatabaseManager(str(live.parent), live.name)
        manager.add_conversation("1001", "bot_001", "user", "before")
        sqlite_snapshot.snapshot_sqlite(live, payload)
        context = ContextManager(str(root / "data"))
        panel, _ = _build_panel(root, context_manager=context, database=(live.parent, live.name))
        upload = root / "upload"
        upload.mkdir()
        snapshot_ready, release = threading.Event(), threading.Event()
        real_snapshot = sqlite_snapshot.snapshot_sqlite

        def snapshot(source, target, **kwargs):
            real_snapshot(source, target, **kwargs)
            if Path(source) == live and Path(target).name == "database.sqlite":
                snapshot_ready.set()
                if not release.wait(8):
                    raise TimeoutError("restore snapshot gate was not released")

        def fail_files(*_args):
            raise OSError("injected file publication failure")

        transaction = writer = None
        try:
            with patch.object(sqlite_snapshot, "snapshot_sqlite", snapshot), patch.object(panel, "_restore_from", fail_files):
                transaction = asyncio.create_task(panel._restore_persona_data(
                    upload, None, {"database", "ban"}, database=(payload, live)))
                await _until(snapshot_ready.is_set)
                writer = asyncio.create_task(asyncio.to_thread(
                    manager.add_conversation, "1001", "bot_001", "agent", "late"))
                await asyncio.sleep(0.1)
                writer_waited = not writer.done()
                release.set()
                errors = await asyncio.gather(transaction, return_exceptions=True)
                await writer
            contents = _contents(live)
            assert isinstance(errors[0], OSError), errors
            assert contents == ["before", "late"], contents
            assert writer_waited, "database writer must wait for publication and compensation"
        finally:
            release.set()
            pending = [t for t in (transaction, writer) if t is not None]
            await asyncio.gather(*pending, return_exceptions=True)
            await panel.stop()
            sql_database.get_engine().dispose()


async def test_legacy_backup_accepts_only_missing_lazy_default_session():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        context = ContextManager(str(root / "data"))
        panel, data = _build_panel(root, context_manager=context)
        index = {"active": "sess_main", "sessions": [
            {"id": "sess_main", "name": "默认会话", "created": 1700000000}]}
        content = _zip_bytes({"contexts/bot_001/private/1001/session_index.json": json.dumps(index)})
        try:
            async with _client(panel) as client:
                auth = await _login(client)
                result = await _restore(client, auth, content, ["contexts"])
                assert result.status_code == 200, result.text
                assert await context.load_context("bot_001", "private", "1001") == []
                index["sessions"][0]["id"] = index["active"] = "sess_missing"
                invalid = _zip_bytes({"contexts/bot_001/private/1002/session_index.json": json.dumps(index)})
                result = await _restore(client, auth, invalid, ["contexts"])
                assert result.status_code == 400, result.text
                assert not (data / "contexts/bot_001/private/1002").exists()
        finally:
            await panel.stop()


async def test_jsonl_snapshot_waits_for_partial_write_and_queues_following_append():
    from mohobot.file_store import JSONLWriter, snapshot_jsonl

    with tempfile.TemporaryDirectory() as td:
        path, snapshot = Path(td) / "live.jsonl", Path(td) / "snapshot.jsonl"
        writer = JSONLWriter(path)
        await writer.append({"id": "before"})
        entered, release = asyncio.Event(), asyncio.Event()
        real_write = writer._file.write

        async def split_write(line):
            middle = len(line) // 2
            await real_write(line[:middle])
            await writer._file.flush()
            entered.set()
            await release.wait()
            return await real_write(line[middle:])

        first = copy = after = None
        try:
            with patch.object(writer._file, "write", split_write):
                first = asyncio.create_task(writer.append({"id": "in-progress"}))
                await entered.wait()
                copy = asyncio.create_task(snapshot_jsonl(path, snapshot))
                await asyncio.sleep(0)
                after = asyncio.create_task(writer.append({"id": "after"}))
                assert not copy.done() and not after.done()
                release.set()
                await asyncio.wait_for(asyncio.gather(first, copy, after), 8)
            packaged = [json.loads(line)["id"] for line in snapshot.read_bytes().splitlines()]
            live = [json.loads(line)["id"] for line in path.read_bytes().splitlines()]
            assert packaged == ["before", "in-progress"], packaged
            assert live == ["before", "in-progress", "after"], live
        finally:
            release.set()
            await asyncio.gather(*(t for t in (first, copy, after) if t), return_exceptions=True)
            await writer.close()


async def test_cancelled_history_snapshot_drains_copy_and_keeps_archive_writes():
    from contextlib import contextmanager
    from mohobot.file_store import JSONLWriter, snapshot_jsonl

    with tempfile.TemporaryDirectory() as td:
        path, snapshot = Path(td) / "live.jsonl", Path(td) / "snapshot.jsonl"
        writer = JSONLWriter(path)
        await writer.append({"id": "before"})
        entered, release = threading.Event(), threading.Event()
        real_open = Path.open

        @contextmanager
        def gated_open(this, *args, **kwargs):
            with real_open(this, *args, **kwargs) as stream:
                if this == path and args and args[0] == "rb":
                    entered.set()
                    if not release.wait(8):
                        raise TimeoutError("snapshot copy gate not released")
                yield stream

        copy = append = None
        try:
            with patch.object(Path, "open", gated_open):
                copy = asyncio.create_task(snapshot_jsonl(path, snapshot))
                await _until(entered.is_set)
                copy.cancel()
                await asyncio.sleep(0)
                append = asyncio.create_task(writer.append({"id": "after"}))
                await asyncio.sleep(0.02)
                assert not copy.done() and not append.done()
                release.set()
                result = await asyncio.gather(copy, return_exceptions=True)
                assert isinstance(result[0], asyncio.CancelledError)
                await append
            assert [json.loads(line)["id"] for line in path.read_bytes().splitlines()] == ["before", "after"]
        finally:
            release.set()
            await asyncio.gather(*(t for t in (copy, append) if t), return_exceptions=True)
            await writer.close()


async def test_restore_drains_whole_turn_and_nested_db_work_during_exclusive_wait():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database, sqlite_snapshot
    from mohobot.db.maintenance import database_gate
    from mohobot.message_handler import MessageHandler
    from mohobot.models.onebot import PrivateMessageEvent

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        live, payload = root / "db/live.sqlite", root / "payload.sqlite"
        manager = DatabaseManager(str(live.parent), live.name)
        # A second manager/engine for the SAME path must share admission.
        other = DatabaseManager(str(live.parent), live.name)
        manager.add_conversation("1001", "bot_001", "user", "before")
        sqlite_snapshot.snapshot_sqlite(live, payload)
        context = ContextManager(str(root / "data"))
        panel, _ = _build_panel(root, context_manager=context, database=(live.parent, live.name))
        handler = MessageHandler(None, context, None, None, database_manager=other)
        ready, release = asyncio.Event(), asyncio.Event()
        gate = database_gate(live)
        upload = root / "upload"
        upload.mkdir()

        async def completed_turn():
            async with handler._database_persistence_scope():
                await context.append_context("bot_001", "private", "1001", [
                    {"role": "user", "content": "turn-user"},
                    {"role": "assistant", "content": "turn-agent"}])
                ready.set()
                await release.wait()
                await handler._persist_legacy_turn(
                    "bot_001", "private", "1001", PrivateMessageEvent.from_dict(_private("turn")),
                    "turn-user", "turn-agent")

        def fail_files(*_args):
            raise OSError("injected file publication failure")

        turn = transaction = None
        try:
            turn = asyncio.create_task(completed_turn())
            await ready.wait()
            with patch.object(panel, "_restore_from", fail_files):
                transaction = asyncio.create_task(panel._restore_persona_data(
                    upload, None, {"database", "ban"}, database=(payload, live)))
                await _until(lambda: gate._waiting == 1)
                assert not context.maintenance_lock.locked(), "restore must not invert DB/context order"
                release.set()
                await asyncio.wait_for(turn, 8)
                result = await asyncio.gather(transaction, return_exceptions=True)
                assert isinstance(result[0], OSError), result
            assert _contents(live) == ["before", "turn-user", "turn-agent"]
            assert gate._active == 0 and not gate._exclusive and gate._waiting == 0
        finally:
            release.set()
            await asyncio.gather(*(t for t in (turn, transaction) if t), return_exceptions=True)
            await panel.stop()
            manager._engine.dispose()
            sql_database.get_engine().dispose()


async def test_cancelled_restore_admission_wait_does_not_leak_exclusive_lease():
    from mohobot.db.maintenance import database_gate

    gate = database_gate(Path(tempfile.gettempdir()) / "synthetic-cancel-admission.sqlite")
    entered, release = asyncio.Event(), asyncio.Event()

    async def shared():
        async with gate.shared_async():
            entered.set()
            await release.wait()

    async def exclusive():
        async with gate.exclusive_async():
            raise AssertionError("cancelled restore must never enter its body")

    writer = asyncio.create_task(shared())
    waiter = None
    try:
        await entered.wait()
        waiter = asyncio.create_task(exclusive())
        await _until(lambda: gate._waiting == 1)
        for _ in range(3):
            waiter.cancel()
            await asyncio.sleep(0)
        # Cancelling admission must not wait for an unrelated active borrower.
        result = await asyncio.wait_for(asyncio.gather(waiter, return_exceptions=True), 8)
        assert isinstance(result[0], asyncio.CancelledError), result
        assert gate._active == 1 and gate._waiting == 0 and not gate._exclusive
        release.set()
        await writer
        assert gate._active == 0
        async with gate.exclusive_async():
            pass
    finally:
        release.set()
        await asyncio.gather(*(t for t in (writer, waiter) if t), return_exceptions=True)


async def test_cancelled_db_turn_retains_lease_until_both_worker_writes_finish():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database
    from mohobot.db.maintenance import database_gate
    from mohobot.message_handler import MessageHandler
    from mohobot.models.onebot import PrivateMessageEvent

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        live = root / "db/live.sqlite"
        manager = DatabaseManager(str(live.parent), live.name)
        handler = MessageHandler(None, None, None, None, database_manager=manager)
        gate = database_gate(live)
        entered, release = threading.Event(), threading.Event()
        real_add = manager.add_conversation

        def write(*args, **kwargs):
            if args[2] == "user":
                entered.set()
                if not release.wait(8):
                    raise TimeoutError("DB worker gate not released")
            return real_add(*args, **kwargs)

        async def maintenance():
            async with gate.exclusive_async():
                assert _contents(live) == ["turn-user", "turn-agent"]

        turn = exclusive = None
        try:
            with patch.object(manager, "add_conversation", write):
                turn = asyncio.create_task(handler._persist_legacy_turn(
                    "bot_001", "private", "1001", PrivateMessageEvent.from_dict(_private("turn")),
                    "turn-user", "turn-agent"))
                await _until(entered.is_set)
                turn.cancel()
                await asyncio.sleep(0)
                exclusive = asyncio.create_task(maintenance())
                await _until(lambda: gate._waiting == 1)
                assert not turn.done() and not exclusive.done()
                release.set()
                result = await asyncio.gather(turn, return_exceptions=True)
                assert isinstance(result[0], asyncio.CancelledError), result
                await asyncio.wait_for(exclusive, 8)
            assert gate._active == 0 and gate._waiting == 0 and not gate._exclusive
        finally:
            release.set()
            await asyncio.gather(*(t for t in (turn, exclusive) if t), return_exceptions=True)
            sql_database.get_engine().dispose()


async def test_restore_waits_for_checked_out_connection_before_snapshot():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database, sqlite_snapshot
    from mohobot.db.maintenance import database_gate

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        live, payload = root / "db/live.sqlite", root / "payload.sqlite"
        manager = DatabaseManager(str(live.parent), live.name)
        manager.add_conversation("1001", "bot_001", "user", "before")
        sqlite_snapshot.snapshot_sqlite(live, payload)
        panel, _ = _build_panel(root, database=(live.parent, live.name))
        upload = root / "upload"
        upload.mkdir()
        connection = manager._engine.connect()
        gate = database_gate(live)
        observed = []
        snapshot = sqlite_snapshot.snapshot_sqlite

        def record_snapshot(*args, **kwargs):
            observed.append("snapshot")
            return snapshot(*args, **kwargs)

        def fail_files(*_args):
            raise OSError("injected file publication failure")

        task = None
        try:
            with patch.object(sqlite_snapshot, "snapshot_sqlite", record_snapshot), patch.object(panel, "_restore_from", fail_files):
                task = asyncio.create_task(panel._restore_persona_data(
                    upload, None, {"database", "ban"}, database=(payload, live)))
                await _until(lambda: gate._waiting == 1)
                assert observed == [] and not task.done()
                connection.close()
                result = await asyncio.gather(task, return_exceptions=True)
                assert isinstance(result[0], OSError), result
                assert observed == ["snapshot"]
            assert gate._active == 0 and gate._waiting == 0 and not gate._exclusive
        finally:
            connection.close()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await panel.stop()
            sql_database.get_engine().dispose()


async def test_slow_context_summarization_does_not_hold_database_admission():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database
    from mohobot.db.maintenance import database_gate
    from mohobot.message_handler import MessageHandler
    from mohobot.models.onebot import PrivateMessageEvent

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        manager = DatabaseManager(str(root / "db"), "live.sqlite")
        started, release = asyncio.Event(), asyncio.Event()

        async def summarizer(_head):
            started.set()
            await release.wait()
            return "summary"

        context = ContextManager(str(root / "data"), summarizer=summarizer, trim_at_rounds=2,
                                 trim_remove_rounds=1)
        # Two completed rounds cross the configured compaction threshold.
        await context.append_context("bot_001", "private", "1001", [
            {"role": "user", "content": "first"}, {"role": "assistant", "content": "answer"}])
        handler = MessageHandler(None, context, None, None, database_manager=manager)
        gate = database_gate(root / "db/live.sqlite")

        async def turn():
            async with handler._context_compaction_scope():
                async with handler._database_persistence_scope():
                    await context.append_context("bot_001", "private", "1001", [
                        {"role": "user", "content": "second"},
                        {"role": "assistant", "content": "reply"}])
                    await handler._persist_legacy_turn(
                        "bot_001", "private", "1001", PrivateMessageEvent.from_dict(_private("turn")),
                        "second", "reply")

        task = asyncio.create_task(turn())
        try:
            await asyncio.wait_for(started.wait(), 8)
            assert not task.done()
            async with gate.exclusive_async():
                assert _contents(root / "db/live.sqlite") == ["second", "reply"]
                # A restore could now replace the generation while summary is
                # in flight. Its stale merge must not resurrect that generation.
                await context.clear_context("bot_001", "private", "1001")
            release.set()
            await asyncio.wait_for(task, 8)
            assert await context.load_context("bot_001", "private", "1001") == []
            assert gate._active == 0 and not gate._exclusive
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            sql_database.get_engine().dispose()


async def test_queued_async_admissions_do_not_starve_accepted_database_worker():
    from mohobot.db.database_manager import DatabaseManager
    from mohobot.db import sql_database
    from mohobot.db.maintenance import database_gate

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "db/live.sqlite"
        manager = DatabaseManager(str(path.parent), path.name)
        gate = database_gate(path)
        ready, write, exclusive_entered, release_exclusive = (
            asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event())
        admitted = []

        async def accepted_turn():
            async with manager.persistence_scope():
                ready.set()
                await write.wait()
                await asyncio.to_thread(manager.add_conversation,
                                        "1001", "bot_001", "user", "accepted")

        async def maintenance():
            async with gate.exclusive_async():
                exclusive_entered.set()
                await release_exclusive.wait()

        async def queued_turn():
            async with manager.persistence_scope():
                admitted.append(True)

        accepted = asyncio.create_task(accepted_turn())
        exclusive = None
        waiters = []
        try:
            await ready.wait()
            exclusive = asyncio.create_task(maintenance())
            await _until(lambda: gate._waiting == 1)
            # More waiters than asyncio's default executor capacity.
            waiters = [asyncio.create_task(queued_turn()) for _ in range(64)]
            await asyncio.sleep(0.02)
            assert not admitted
            write.set()
            await asyncio.wait_for(accepted, 8)
            await asyncio.wait_for(exclusive_entered.wait(), 8)
            assert not admitted
            release_exclusive.set()
            await asyncio.wait_for(asyncio.gather(exclusive, *waiters), 8)
            assert len(admitted) == 64 and _contents(path) == ["accepted"]
            assert gate._active == 0 and gate._waiting == 0 and not gate._async_waiters
        finally:
            write.set()
            release_exclusive.set()
            for pending in (accepted, exclusive, *waiters):
                if pending is not None and not pending.done():
                    pending.cancel()
            await asyncio.gather(*(t for t in (accepted, exclusive, *waiters) if t),
                                 return_exceptions=True)
            sql_database.get_engine().dispose()


async def test_history_snapshot_keeps_large_complete_lines_and_live_partial_suffix():
    from mohobot.file_store import snapshot_jsonl

    with tempfile.TemporaryDirectory() as td:
        path, snapshot = Path(td) / "live.jsonl", Path(td) / "snapshot.jsonl"
        complete = (json.dumps({"text": "中文🙂" * 30000}, ensure_ascii=False) + "\n").encode("utf-8")
        partial = b'{"unfinished":'
        path.write_bytes(complete + partial)
        await snapshot_jsonl(path, snapshot)
        assert snapshot.read_bytes() == complete
        assert path.read_bytes() == complete + partial, "snapshot must never repair/truncate the live archive"
