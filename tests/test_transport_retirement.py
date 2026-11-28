"""Group membership, private forwards, and outbound archive ownership regressions."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile

from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.bot_manager import BotManager
from mohobot.services.task_supervisor import TaskSupervisor
from mohobot.ws_server import WSServer


class _Socket:
    def __init__(self, manager, bot_id, *, ack=True):
        self.manager = manager
        self.bot_id = bot_id
        self.ack = ack
        self.retcode = 0
        self.payloads = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def send(self, raw):
        self.entered.set()
        await self.release.wait()
        payload = json.loads(raw)
        self.payloads.append(payload)
        if self.ack and payload.get("echo"):
            await self.manager.handle_api_response(self.bot_id, {
                "echo": payload["echo"],
                "status": "failed" if self.retcode else "ok",
                "retcode": self.retcode,
                "data": {"message_id": len(self.payloads)},
            })


def _server(folder, *, supervisor=None, ack=True):
    manager = BotManager(folder)
    config = manager.create_bot(qq=111)
    socket = _Socket(manager, config.bot_id, ack=ack)
    instance = manager.register(111, socket)
    server = WSServer(
        manager, data_dir=folder, outbound_interval=0,
        task_supervisor=supervisor,
    )
    server._ARCHIVE_ECHO_TIMEOUT = 0.02
    return server, manager, instance, socket


def _rows(folder, bot_id, user_id=444):
    path = Path(folder) / "history" / bot_id / "private" / f"{user_id}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _forward():
    return {"user_id": 444, "messages": [
        {"type": "node", "data": {
            "user_id": "111", "nickname": "synthetic sender",
            "content": [{"type": "text", "data": {"text": "synthetic forward"}}],
        }},
    ]}


async def test_other_member_leaving_or_kicked_keeps_group_bot_membership():
    for subtype in ("leave", "kick"):
        with tempfile.TemporaryDirectory() as folder:
            server, manager, first, _ = _server(folder)
            second_config = manager.create_bot(qq=222)
            second = manager.register(222, _Socket(manager, second_config.bot_id))
            try:
                for instance in (first, second):
                    manager.note_group_message(instance.bot_id, 999)
                manager._group_pick_cache[("999", "sample")] = (first.bot_id, 0)
                for instance in (first, second):
                    await server._dispatch(instance, {
                        "post_type": "notice", "notice_type": "group_decrease",
                        "sub_type": subtype, "group_id": 999,
                        "self_id": instance.qq, "user_id": 333,
                    })
                assert manager._group_bots["999"] == {first.bot_id, second.bot_id}
                assert ("999", "sample") in manager._group_pick_cache
            finally:
                await server.stop()


async def test_bot_own_group_decrease_updates_cache_even_when_disabled():
    for subtype, user_id in (("leave", "111"), ("kick", 111), ("kick_me", None)):
        with tempfile.TemporaryDirectory() as folder:
            server, manager, instance, _ = _server(folder)
            try:
                manager.note_group_message(instance.bot_id, 999)
                manager._group_pick_cache[("999", "sample")] = (instance.bot_id, 0)
                instance.config.enabled = False
                await server._dispatch(instance, {
                    "post_type": "notice", "notice_type": "group_decrease",
                    "sub_type": subtype, "group_id": 999, "user_id": user_id,
                })
                assert "999" not in manager._group_bots
                assert ("999", "sample") not in manager._group_pick_cache
            finally:
                await server.stop()


async def test_private_forward_disabled_bot_has_no_send_or_tracking():
    with tempfile.TemporaryDirectory() as folder:
        server, manager, instance, socket = _server(folder)
        try:
            instance.config.enabled = False
            result = await server.send_to_bot(instance.bot_id, "send_private_forward_msg", _forward())
            assert result is None
            assert socket.payloads == []
            assert not manager._pending_sent and not manager._pending_responses
            assert not server._archive_writers
        finally:
            await server.stop()


async def test_private_forward_uses_message_queue_and_rechecks_disabled_bot():
    with tempfile.TemporaryDirectory() as folder:
        server, manager, instance, socket = _server(folder)
        socket.release.clear()
        first = asyncio.create_task(server.send_private_msg(instance.bot_id, 444, "first"))
        second = None
        try:
            await asyncio.wait_for(socket.entered.wait(), 1)
            second = asyncio.create_task(server.send_to_bot(instance.bot_id, "send_private_forward_msg", _forward()))
            # Let the second request enter either the queue or the socket-lock wait.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            instance.config.enabled = False
            socket.release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 1)
            assert [item["action"] for item in socket.payloads] == ["send_private_msg"]
        finally:
            socket.release.set()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
            await server.stop()
        assert len(_rows(folder, instance.bot_id)) == 1
        assert not manager._pending_sent and not manager._pending_responses


async def test_private_forward_echo_identity_and_content_are_archived_once():
    for wait_response in (False, True):
        with tempfile.TemporaryDirectory() as folder:
            server, manager, instance, socket = _server(folder)
            try:
                result = await server.send_to_bot(
                    instance.bot_id, "send_private_forward_msg", _forward(),
                    wait_response=wait_response,
                )
                assert (result is not None) == wait_response
                if result:
                    assert result["data"]["message_id"] == 1
            finally:
                await server.stop()
            rows = _rows(folder, instance.bot_id)
            assert len(socket.payloads) == len(rows) == 1
            assert socket.payloads[0]["echo"].startswith("send:private:444:")
            assert rows[0]["message_id"] == "1"
            assert rows[0]["post_type"] == "message_sent"
            assert rows[0]["message"][0]["data"]["text"] == "【合并转发】\nsynthetic sender: synthetic forward"
            assert instance.is_my_message("private", 444, 1)
            assert not manager._pending_sent and not manager._pending_responses


async def test_private_forward_negative_ack_does_not_create_archive():
    with tempfile.TemporaryDirectory() as folder:
        server, manager, instance, socket = _server(folder)
        socket.retcode = 100
        try:
            result = await server.send_to_bot(
                instance.bot_id, "send_private_forward_msg", _forward(), wait_response=True,
            )
            assert result["retcode"] == 100
        finally:
            await server.stop()
        assert _rows(folder, instance.bot_id) == []
        assert not manager._pending_sent and not manager._pending_responses


async def test_archive_handoff_after_supervisor_closed_is_drained_by_transport():
    with tempfile.TemporaryDirectory() as folder:
        supervisor = TaskSupervisor()
        server, manager, instance, socket = _server(folder, supervisor=supervisor, ack=False)
        await supervisor.shutdown()
        try:
            await server.send_private_msg(instance.bot_id, 444, "sent without echo")
        finally:
            await server.stop()
        rows = _rows(folder, instance.bot_id)
        assert len(socket.payloads) == len(rows) == 1
        assert rows[0]["message_id"].startswith("local:")
        assert not manager._pending_sent and not manager._pending_responses
        assert not server._archive_tasks and not server._archive_writers


async def test_supervisor_cancellation_after_socket_start_keeps_late_echo_archive():
    with tempfile.TemporaryDirectory() as folder:
        supervisor = TaskSupervisor()
        server, manager, instance, socket = _server(folder, supervisor=supervisor)
        socket.release.clear()
        task = supervisor.create_task(
            server.send_private_msg(instance.bot_id, 444, "sent during cancellation"),
            name="synthetic-sender", owner="events",
        )
        try:
            await asyncio.wait_for(socket.entered.wait(), 1)
            await supervisor.shutdown()
            assert task.cancelled()
            socket.release.set()
        finally:
            socket.release.set()
            await server.stop()
        rows = _rows(folder, instance.bot_id)
        assert len(socket.payloads) == len(rows) == 1
        assert rows[0]["message_id"] == "1"
        assert not manager._pending_sent and not manager._pending_responses


async def test_stop_drains_ack_waiter_then_archive_before_closing_writers():
    with tempfile.TemporaryDirectory() as folder:
        server, manager, instance, socket = _server(folder, ack=False)
        task = asyncio.create_task(server.send_to_bot(
            instance.bot_id, "send_private_msg", {"user_id": 444, "message": "awaiting echo"},
            wait_response=True, timeout=100,
        ))
        try:
            await asyncio.wait_for(socket.entered.wait(), 1)
            await asyncio.wait_for(server.stop(), 1)
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
            rows = _rows(folder, instance.bot_id)
            assert len(rows) == 1 and rows[0]["message_id"].startswith("local:")
            assert not server._send_tasks and not server._archive_tasks
            assert not server._archive_writers
            assert not manager._pending_sent and not manager._pending_responses
            await server.send_private_msg(instance.bot_id, 444, "too late")
            assert len(socket.payloads) == 1
        finally:
            await server.stop()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_stop_keeps_real_echo_reader_and_bot_identity_until_archive_finishes():
    with tempfile.TemporaryDirectory() as folder:
        manager = BotManager(folder)
        config = manager.create_bot(qq=111)
        server = WSServer(manager, host="127.0.0.1", port=0, data_dir=folder, outbound_interval=0)
        server._ARCHIVE_ECHO_TIMEOUT = 1
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        client = await connect(f"ws://127.0.0.1:{port}", additional_headers={"X-Self-ID": "111"})
        stopping = None
        try:
            async with asyncio.timeout(1):
                while manager.get(config.bot_id) is None:
                    await asyncio.sleep(0)
            await server.send_private_msg(config.bot_id, 444, "late local echo")
            payload = json.loads(await asyncio.wait_for(client.recv(), 1))
            stopping = asyncio.create_task(server.stop())
            async with asyncio.timeout(1):
                while not server._stopping:
                    await asyncio.sleep(0)
            # The incoming event gate is closed, but response routing stays live.
            await server._dispatch(manager.get(config.bot_id), {
                "post_type": "notice", "notice_type": "group_decrease",
                "sub_type": "kick_me", "group_id": 999, "user_id": 111,
            })
            await client.send(json.dumps({
                "echo": payload["echo"], "status": "ok", "retcode": 0,
                "data": {"message_id": 55},
            }))
            await asyncio.wait_for(stopping, 2)
            rows = _rows(folder, config.bot_id)
            assert len(rows) == 1 and rows[0]["message_id"] == "55"
            assert rows[0]["self_id"] == 111
            assert not manager._pending_sent and not manager._pending_responses
        finally:
            await client.close()
            if stopping is not None:
                await asyncio.gather(stopping, return_exceptions=True)
            await server.stop()


async def test_confirmed_archive_write_survives_caller_or_transport_cancellation():
    for cancel_via in ("caller", "transport"):
        with tempfile.TemporaryDirectory() as folder:
            server, manager, instance, socket = _server(folder)
            entered, release = asyncio.Event(), asyncio.Event()
            write_archive = server._write_archive_line

            async def held_archive(*args, **kwargs):
                entered.set()
                await release.wait()
                await write_archive(*args, **kwargs)

            server._write_archive_line = held_archive
            sending = asyncio.create_task(server.send_to_bot(
                instance.bot_id, "send_private_msg",
                {"user_id": 444, "message": "confirmed before cancellation"},
                wait_response=True,
            ))
            stopping = None
            try:
                await asyncio.wait_for(entered.wait(), 1)
                if cancel_via == "caller":
                    sending.cancel()
                else:
                    stopping = asyncio.create_task(server.stop())
                await asyncio.wait_for(asyncio.gather(sending, return_exceptions=True), 1)
                assert sending.cancelled()
                assert server._archive_tasks, "confirmed archive must retain an owner"
                release.set()
                if stopping is not None:
                    await asyncio.wait_for(stopping, 1)
                await server.stop()
                rows = _rows(folder, instance.bot_id)
                assert len(socket.payloads) == len(rows) == 1
                assert rows[0]["message_id"] == "1"
                assert not manager._pending_sent and not manager._pending_responses
            finally:
                release.set()
                if not sending.done():
                    sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
                if stopping is not None:
                    await asyncio.gather(stopping, return_exceptions=True)
                await server.stop()


async def _assert_cancelled_shutdown_keeps_archive_owned(shutdown_method):
    with tempfile.TemporaryDirectory() as folder:
        server, manager, instance, socket = _server(folder)
        entered, release, scheduler_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        path = server._archive_paths(instance.bot_id, "private", 444)[0]
        writer = server._get_archive_writer(path)
        await writer._ensure_open()
        append = writer.append
        close_scheduler = server._outbound_scheduler.close

        async def held_append(event):
            entered.set()
            await release.wait()
            await append(event)

        async def observed_scheduler_close():
            await close_scheduler()
            scheduler_closed.set()

        writer.append = held_append
        server._outbound_scheduler.close = observed_scheduler_close
        stopping = retry = None
        try:
            await server.send_private_msg(instance.bot_id, 444, "confirmed before shutdown cancellation")
            await asyncio.wait_for(entered.wait(), 1)
            archive_task, = server._archive_tasks
            assert instance.is_my_message("private", 444, 1)
            stopping = asyncio.create_task(getattr(server, shutdown_method)())
            await asyncio.wait_for(scheduler_closed.wait(), 1)
            stopping.cancel()
            await asyncio.wait_for(asyncio.gather(stopping, return_exceptions=True), 1)
            assert stopping.cancelled(), "shutdown cancellation must reach its caller"
            assert not archive_task.done(), "shutdown cancellation must not cancel the archive"
            assert archive_task in server._archive_tasks, "pending archive must retain its owner"
            assert server._archive_writers[path] is writer
            assert writer._file is not None and not writer._file.closed
            assert _rows(folder, instance.bot_id) == []

            scheduler_closed.clear()
            retry = asyncio.create_task(getattr(server, shutdown_method)())
            await asyncio.wait_for(scheduler_closed.wait(), 1)
            assert not retry.done(), "retry must drain the same pending archive"
            assert writer._file is not None and not writer._file.closed
            release.set()
            await asyncio.wait_for(retry, 1)
            await server.stop()
            rows = _rows(folder, instance.bot_id)
            assert len(socket.payloads) == len(rows) == 1
            assert rows[0]["message_id"] == "1"
            assert archive_task.done() and not archive_task.cancelled()
            assert not server._send_tasks and not server._archive_tasks
            assert not server._archive_writers and writer._file is None
            assert not manager._pending_sent and not manager._pending_responses
        finally:
            release.set()
            if stopping is not None:
                if not stopping.done():
                    stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
            if retry is not None:
                await asyncio.gather(retry, return_exceptions=True)
            await asyncio.wait_for(server.stop(), 1)


async def test_stop_waiter_cancellation_preserves_confirmed_archive_for_retry():
    await _assert_cancelled_shutdown_keeps_archive_owned("stop")


async def test_close_waiter_cancellation_preserves_confirmed_archive_for_retry():
    await _assert_cancelled_shutdown_keeps_archive_owned("close")
