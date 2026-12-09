"""Offline keyword editor regressions: temporary files, fake transport, authenticated ASGI."""

import asyncio
import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from mohobot.bot_manager import BotInstance, BotManager
from mohobot.context_manager import ContextManager
from mohobot.file_store import _get_lock
from mohobot.models.config import BotConfig
from mohobot.persona_service import (
    BotConfigNotFoundError,
    DEFAULT_PERSONA_ID,
    PersonaService,
)
from mohobot.services.keyword_editor import (
    KeywordReplyConflictError,
    KeywordReplyEditorError,
    build_keyword_reply_editor,
    keyword_reply_baseline,
    validate_keyword_reply_entries,
)
from mohobot.web_panel.app import WebPanel


def _entries(mapping):
    return [{"keyword": key, "reply": value} for key, value in mapping.items()]


class KeywordEditorHelperTests(unittest.TestCase):
    def test_ordered_view_and_baseline_bind_bot_content_order_and_version(self):
        mapping = {"10": "ten", "2": "two", "1": "one", "__proto__": "safe"}
        view = build_keyword_reply_editor("bot_001", mapping)
        self.assertEqual(view["version"], 1)
        self.assertTrue(view["editable"])
        self.assertEqual([row["keyword"] for row in view["entries"]], list(mapping))
        self.assertRegex(view["baseline"], r"^v1:[0-9a-f]{64}$")
        self.assertNotEqual(view["baseline"], keyword_reply_baseline("bot_002", mapping))
        self.assertNotEqual(view["baseline"], keyword_reply_baseline("bot_001", dict(reversed(list(mapping.items())))))
        self.assertNotEqual(view["baseline"], keyword_reply_baseline("bot_001", {**mapping, "1": "changed"}))
        with patch("mohobot.services.keyword_editor.EDITOR_VERSION", 2):
            self.assertNotEqual(view["baseline"], keyword_reply_baseline("bot_001", mapping))
        view["entries"][0]["reply"] = "local edit"
        self.assertEqual(mapping["10"], "ten")

    def test_malformed_and_unsupported_views_are_read_only(self):
        for value in (None, [], "old", {"bad": ["reply"]}, {"bad": 1}):
            with self.subTest(value=value):
                view = build_keyword_reply_editor("bot_001", value)
                self.assertFalse(view["editable"])
                self.assertEqual(view["entries"], [])
                self.assertTrue(view["message"])
        view = build_keyword_reply_editor("bot_001", {"a": "reply"}, supported=False)
        self.assertFalse(view["editable"])
        self.assertEqual(view["entries"], _entries({"a": "reply"}))
        self.assertIn("安全保存", view["message"])

    def test_existing_blank_and_case_duplicates_allow_reply_edits(self):
        current = {"  ": "old", "Foo": "one", "foo": "two"}
        changed = {"  ": "\n", "Foo": "edited", "foo": "two"}
        self.assertEqual(validate_keyword_reply_entries(_entries(changed), current), changed)
        for submitted, row in (
            ([{"keyword": "Foo", "reply": "a"}, {"keyword": "FOO", "reply": "b"}], 2),
            ([{"keyword": "FOO", "reply": "a"}, {"keyword": "foo", "reply": "b"}], 1),
            ([{"keyword": "\t", "reply": "a"}], 1),
            ([{"keyword": "Foo", "reply": "a"}, {"keyword": "Foo", "reply": "b"}], 2),
        ):
            with self.subTest(submitted=submitted):
                with self.assertRaises(KeywordReplyEditorError) as caught:
                    validate_keyword_reply_entries(submitted, current)
                self.assertEqual(caught.exception.detail["field"], "keyword_reply_entries")
                self.assertEqual(caught.exception.detail["row"], row)
        # A rename may reuse a removed lower-equivalent key, and never trims it.
        self.assertEqual(validate_keyword_reply_entries(_entries({"FOO": "renamed"}), current), {"FOO": "renamed"})
        self.assertEqual(validate_keyword_reply_entries(_entries({"  new  ": "body"}), {}), {"  new  ": "body"})


class KeywordEditorServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="keyword-editor-service-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bots = BotManager(self.tmp.name)
        self.contexts = ContextManager(self.tmp.name, trim_at_rounds=1000)
        self.service = PersonaService(self.tmp.name, self.bots, self.contexts)
        await self.service.startup()
        self.bot = self.bots.create_bot("before")
        self.bot_id = self.bot.bot_id
        self.path = self.bots._bot_config_path(self.bot_id)
        self.instance = BotInstance(self.bot_id, None, self.bot)
        self.bots._bots[self.bot_id] = self.instance

    def raw(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seed(self, mapping, **fields):
        raw = self.raw()
        raw.update(fields)
        raw["keyword_replies"] = copy.deepcopy(mapping)
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return keyword_reply_baseline(self.bot_id, mapping)

    async def save(self, entries, baseline, data=None):
        return await self.service.update_bot_config(
            self.bot_id,
            {} if data is None else data,
            keyword_reply_entries=entries,
            keyword_reply_baseline=baseline,
        )

    async def test_full_replace_reorder_and_exact_reply_roundtrip(self):
        baseline = self.seed({"10": "ten", "2": "two", "1": "one"}, future={"kept": [1, 2]})
        reply = '  spaces,comma\n[CQ:at,qq=123]<script>text</script>\n'
        submitted = _entries({"2": "two", "__proto__": reply, "10": "ten"})
        cfg = await self.save(submitted, baseline, {"nickname": "after", "unknown": "ignored"})
        self.assertIsInstance(cfg, BotConfig)
        self.assertIs(self.instance.config, cfg)
        self.assertEqual(list(self.raw()["keyword_replies"]), ["2", "__proto__", "10"])
        self.assertEqual(self.raw()["keyword_replies"]["__proto__"], reply)
        self.assertEqual(self.raw()["nickname"], "after")
        self.assertEqual(self.raw()["future"], {"kept": [1, 2]})
        self.assertNotIn("unknown", self.raw())
        self.assertNotIn("keyword_reply_editor", self.raw())
        self.assertNotEqual(baseline, keyword_reply_baseline(self.bot_id, cfg.keyword_replies))

    async def test_order_only_change_writes_and_stale_order_conflicts(self):
        mapping = {"a": "one", "b": "two"}
        baseline = self.seed(mapping)
        old_bytes = self.path.read_bytes()
        cfg = await self.save(_entries(dict(reversed(list(mapping.items())))), baseline)
        self.assertNotEqual(self.path.read_bytes(), old_bytes)
        self.assertEqual(list(cfg.keyword_replies), ["b", "a"])
        latest = self.path.read_bytes()
        published = self.instance.config
        with self.assertRaises(KeywordReplyConflictError):
            await self.save(_entries(mapping), baseline, {"nickname": "must not publish"})
        self.assertEqual(self.path.read_bytes(), latest)
        self.assertIs(self.instance.config, published)

    async def test_changed_content_and_wrong_bot_tokens_conflict(self):
        mapping = {"a": "one"}
        old_baseline = self.seed(mapping)
        self.seed({"a": "updated"})
        for baseline in (old_baseline, keyword_reply_baseline("bot_999", {"a": "updated"})):
            with self.subTest(baseline=baseline):
                old_bytes = self.path.read_bytes()
                with self.assertRaises(KeywordReplyConflictError) as caught:
                    await self.save(_entries({"a": "local"}), baseline, {"nickname": "lost"})
                self.assertEqual(caught.exception.detail["field"], "keyword_reply_baseline")
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)

    async def test_empty_delete_rename_and_readding_blank(self):
        baseline = self.seed({"old": "first", "keep": "second"})
        cfg = await self.save(_entries({"renamed": "first"}), baseline)
        self.assertEqual(cfg.keyword_replies, {"renamed": "first"})
        cfg = await self.save([], keyword_reply_baseline(self.bot_id, cfg.keyword_replies))
        self.assertEqual(cfg.keyword_replies, {})
        self.assertEqual(self.raw()["keyword_replies"], {})
        with self.assertRaises(KeywordReplyEditorError):
            await self.save(_entries({"  ": "invalid"}), keyword_reply_baseline(self.bot_id, {}))

    async def test_invalid_entries_are_all_or_nothing_with_ordinary_patch(self):
        baseline = self.seed({"existing": "old"})
        invalid = [
            None, {}, "bad", [None], [{"keyword": "only"}],
            [{"keyword": "a", "reply": "b", "extra": True}],
            [{"keyword": 5, "reply": "b"}],
            [{"keyword": "a", "reply": None}],
            [{"keyword": "a", "reply": ["bad"]}],
            [{"keyword": "a", "reply": True}],
            [{"keyword": "x", "reply": "one"}, {"keyword": "x", "reply": "two"}],
            [{"keyword": "X", "reply": "one"}, {"keyword": "x", "reply": "two"}],
            [{"keyword": "\n\t", "reply": "one"}],
        ]
        old_bytes = self.path.read_bytes()
        for entries in invalid:
            with self.subTest(entries=entries):
                with self.assertRaises(KeywordReplyEditorError):
                    await self.save(entries, baseline, {"nickname": "must not save"})
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)

    async def test_null_missing_invalid_baselines_and_mixed_legacy_rejected(self):
        baseline = self.seed({})
        for values in (
            {"keyword_reply_entries": None, "keyword_reply_baseline": None},
            {"keyword_reply_entries": []},
            {"keyword_reply_baseline": baseline},
            {"keyword_reply_entries": [], "keyword_reply_baseline": 1},
            {"keyword_reply_entries": [], "keyword_reply_baseline": "bad"},
        ):
            with self.subTest(values=values):
                old_bytes = self.path.read_bytes()
                with self.assertRaises(KeywordReplyEditorError):
                    await self.service.update_bot_config(self.bot_id, {}, **values)
                self.assertEqual(self.path.read_bytes(), old_bytes)
        with self.assertRaises(KeywordReplyEditorError):
            await self.save([], baseline, {"keyword_replies": {"legacy": "mixed"}})

    async def test_real_file_lock_reloads_competing_keyword_change(self):
        baseline = self.seed({"a": "old"})
        reached = asyncio.Event()

        async def save_after_start():
            reached.set()
            return await self.save(_entries({"a": "local"}), baseline, {"nickname": "local"})

        lock = _get_lock(str(self.path.absolute()))
        async with lock:
            saving = asyncio.create_task(save_after_start())
            await asyncio.wait_for(reached.wait(), timeout=2)
            self.assertFalse(saving.done())
            self.assertTrue(self.service.lock.locked())
            # A separate same-file writer owns the real path lock first.
            raw = self.raw()
            raw.update(keyword_replies={"a": "competing"}, nickname="competing")
            self.path.write_text(json.dumps(raw), encoding="utf-8")
            competing = self.path.read_bytes()
        with self.assertRaises(KeywordReplyConflictError):
            await asyncio.wait_for(saving, timeout=2)
        self.assertEqual(self.path.read_bytes(), competing)
        self.assertIs(self.instance.config, self.bot)

    async def test_real_file_lock_retains_competing_unrelated_and_unknown_fields(self):
        baseline = self.seed({"a": "old"}, future={"original": True})
        reached = asyncio.Event()

        async def save_after_start():
            reached.set()
            return await self.save(_entries({"a": "local"}), baseline, {"nickname": "local"})

        async with _get_lock(str(self.path.absolute())):
            saving = asyncio.create_task(save_after_start())
            await asyncio.wait_for(reached.wait(), timeout=2)
            self.assertFalse(saving.done())
            raw = self.raw()
            raw.update(command_prefix="!", future={"competing": [1, 2]}, another_future="keep")
            self.path.write_text(json.dumps(raw), encoding="utf-8")
        cfg = await asyncio.wait_for(saving, timeout=2)
        self.assertEqual(cfg.command_prefix, "!")
        self.assertEqual(cfg.nickname, "local")
        self.assertEqual(self.raw()["future"], {"competing": [1, 2]})
        self.assertEqual(self.raw()["another_future"], "keep")
        self.assertEqual(self.raw()["keyword_replies"], {"a": "local"})

    async def test_save_waits_for_partial_same_file_write_before_reading(self):
        for mode in ("keyword", "conflict", "ordinary"):
            with self.subTest(mode=mode):
                baseline = self.seed({"a": "old"}, future={"keep": True})
                raw = self.raw()
                if mode == "conflict":
                    raw["keyword_replies"] = {"a": "competing"}
                raw["command_prefix"] = "!"
                reached = asyncio.Event()

                async def save_after_start():
                    reached.set()
                    if mode == "ordinary":
                        return await self.service.update_bot_config(self.bot_id, {"nickname": "local"})
                    return await self.save(_entries({"a": "local"}), baseline, {"nickname": "local"})

                saving = None
                try:
                    async with _get_lock(str(self.path.absolute())):
                        self.path.write_text('{"bot_id":', encoding="utf-8")
                        saving = asyncio.create_task(save_after_start())
                        try:
                            await asyncio.wait_for(reached.wait(), timeout=2)
                            self.assertFalse(saving.done(), "save read incomplete bytes before acquiring the file lock")
                        finally:
                            self.path.write_text(json.dumps(raw), encoding="utf-8")
                    if mode == "conflict":
                        with self.assertRaises(KeywordReplyConflictError):
                            await asyncio.wait_for(saving, timeout=2)
                        self.assertEqual(self.raw(), raw)
                    else:
                        cfg = await asyncio.wait_for(saving, timeout=2)
                        self.assertEqual(cfg.nickname, "local")
                        self.assertEqual(cfg.command_prefix, "!")
                        self.assertEqual(self.raw()["future"], {"keep": True})
                        self.assertEqual(self.raw()["keyword_replies"], {"a": "old" if mode == "ordinary" else "local"})
                finally:
                    if saving is not None:
                        await asyncio.wait_for(asyncio.gather(saving, return_exceptions=True), timeout=2)

    async def test_two_concurrent_editors_one_save_one_conflict(self):
        baseline = self.seed({"a": "old"})
        results = await asyncio.gather(
            self.save(_entries({"a": "first"}), baseline),
            self.save(_entries({"a": "second"}), baseline),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(result, BotConfig) for result in results), 1)
        self.assertEqual(sum(isinstance(result, KeywordReplyConflictError) for result in results), 1)
        self.assertEqual(self.raw()["keyword_replies"], self.instance.config.keyword_replies)

    async def test_noop_does_not_write_even_for_sparse_raw_config(self):
        self.path.write_text(json.dumps({"bot_id": self.bot_id, "persona_id": DEFAULT_PERSONA_ID, "future": 7}), encoding="utf-8")
        old_bytes = self.path.read_bytes()
        with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
            await self.service.update_bot_config(self.bot_id, {})
            await self.save([], keyword_reply_baseline(self.bot_id, {}))
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertNotIn("keyword_replies", self.raw())

    async def test_malformed_legacy_values_survive_noop_and_unrelated_save(self):
        for bad in (None, "legacy", [], {"bad": 7}, {"bad": ["old"]}):
            with self.subTest(bad=bad):
                baseline = self.seed(bad, nickname="before", future={"keep": True})
                old_bytes = self.path.read_bytes()
                with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
                    await self.service.update_bot_config(self.bot_id, {"nickname": "before"})
                self.assertEqual(self.path.read_bytes(), old_bytes)
                await self.service.update_bot_config(self.bot_id, {"nickname": "after"})
                self.assertEqual(self.raw()["keyword_replies"], bad)
                self.assertEqual(self.raw()["future"], {"keep": True})
                after = self.path.read_bytes()
                published = self.instance.config
                with self.assertRaises(KeywordReplyEditorError):
                    await self.save([], baseline, {"nickname": "invalid edit"})
                self.assertEqual(self.path.read_bytes(), after)
                self.assertIs(self.instance.config, published)

    async def test_ordinary_save_never_reinstalls_stale_live_keyword_snapshot(self):
        self.bot.keyword_replies = {"stale": "live"}
        self.seed({"latest": "disk"}, future=42)
        cfg = await self.service.update_bot_config(self.bot_id, {"nickname": "ordinary"})
        self.assertEqual(cfg.keyword_replies, {"latest": "disk"})
        self.assertEqual(self.raw()["keyword_replies"], {"latest": "disk"})
        self.assertEqual(self.raw()["future"], 42)

    async def test_file_failures_never_publish_live_and_cleanup_temporary(self):
        baseline = self.seed({"a": "old"})
        old_bytes = self.path.read_bytes()
        for target in ("os.replace", "os.fsync", "tempfile.mkstemp"):
            with self.subTest(target=target):
                with patch("mohobot.persona_service." + target, side_effect=OSError("simulated write failure")):
                    with self.assertRaises(OSError):
                        await self.save(_entries({"a": "new"}), baseline, {"nickname": "new"})
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)
                self.assertEqual(list(self.path.parent.glob(".personas-*.tmp")), [])

    async def test_persona_identity_and_missing_bot_guards_are_preserved(self):
        baseline = self.seed({"a": "old"})
        old_bytes = self.path.read_bytes()
        for data in ({"persona": "legacy"}, {"bot_id": "other"}, {"persona_id": "missing"}):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    await self.save([], baseline, data)
                self.assertEqual(self.path.read_bytes(), old_bytes)
        with self.assertRaises(BotConfigNotFoundError):
            await self.service.update_bot_config("bot_missing", {})
        self.assertFalse((self.root / "bots/bot_missing").exists())
        self.seed({"a": "old"}, bot_id="other")
        wrong_identity = self.path.read_bytes()
        with self.assertRaises(ValueError):
            await self.save([], baseline)
        self.assertEqual(self.path.read_bytes(), wrong_identity)

    async def test_legacy_keyword_dictionary_call_and_return_type_remain_compatible(self):
        self.seed({"old": "reply"}, unknown_existing={"keep": 1})
        cfg = await self.service.update_bot_config(self.bot_id, {"keyword_replies": {"legacy": "reply"}, "nickname": "legacy"})
        self.assertIsInstance(cfg, BotConfig)
        self.assertEqual(cfg.keyword_replies, {"legacy": "reply"})
        self.assertEqual(self.raw()["unknown_existing"], {"keep": 1})


class KeywordEditorAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="keyword-editor-api-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bots = BotManager(self.tmp.name)
        self.contexts = ContextManager(self.tmp.name, trim_at_rounds=1000)
        self.service = PersonaService(self.tmp.name, self.bots, self.contexts)
        asyncio.run(self.service.startup())
        self.bot = self.bots.create_bot("before")
        self.path = self.bots._bot_config_path(self.bot.bot_id)
        self.url = f"/api/bots/{self.bot.bot_id}/config"
        self.audit = SimpleNamespace(write=AsyncMock(), close=AsyncMock())
        audit_patch = patch("mohobot.services.audit.AuditLogger", return_value=self.audit)
        audit_patch.start()
        self.addCleanup(audit_patch.stop)
        sink_patch = patch.object(WebPanel, "_install_log_sink")
        sink_patch.start()
        self.addCleanup(sink_patch.stop)
        self.panel = WebPanel(
            password_hash=WebPanel._hash_password("offline-test-only"),
            data_dir=self.tmp.name,
            config_path=str(self.root / "missing.yaml"),
            bot_manager=self.bots,
            context_manager=self.contexts,
            persona_service=self.service,
        )
        self.panel._tokens["test-token"] = time.time() + 60
        self.client = TestClient(self.panel._app)
        self.addCleanup(self.client.close)
        self.client.headers["Authorization"] = "Bearer test-token"

    def raw(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seed(self, mapping, **fields):
        raw = self.raw()
        raw.update(fields)
        raw["keyword_replies"] = mapping
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    def payload(self, entries=None, baseline=None, data=None):
        view = self.client.get(self.url).json()["keyword_reply_editor"]
        return {
            "data": {} if data is None else data,
            "keyword_reply_entries": view["entries"] if entries is None else entries,
            "keyword_reply_baseline": view["baseline"] if baseline is None else baseline,
        }

    def test_config_get_and_put_require_auth_without_writing(self):
        old_bytes = self.path.read_bytes()
        self.client.headers.clear()
        for method, body in (("GET", None), ("PUT", {"data": {}, "keyword_reply_entries": [], "keyword_reply_baseline": "bad"})):
            response = self.client.request(method, self.url, json=body)
            self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)

    def test_get_numeric_order_fields_and_opaque_baseline(self):
        self.seed({"10": "ten", "2": "two", "1": "one", "__proto__": "reply"})
        old_bytes = self.path.read_bytes()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(set(self.bot.to_dict()).issubset(body))
        self.assertEqual([row["keyword"] for row in body["keyword_reply_editor"]["entries"]], ["10", "2", "1", "__proto__"])
        self.assertEqual(body["keyword_replies"], self.raw()["keyword_replies"])
        self.assertTrue(body["keyword_reply_editor"]["editable"])
        self.assertEqual(self.path.read_bytes(), old_bytes)

    def test_new_save_returns_fresh_view_and_ordinary_changes_keep_token(self):
        self.seed({"first": "reply"})
        initial = self.client.get(self.url).json()["keyword_reply_editor"]
        ordinary = self.client.put(self.url, json={"data": {"nickname": "ordinary"}})
        self.assertEqual(ordinary.json(), {"status": "ok"})
        self.assertEqual(self.client.get(self.url).json()["keyword_reply_editor"]["baseline"], initial["baseline"])
        reply = '  multiline,\n[CQ:at,qq=123]<img src=x onerror="x">\n'
        entries = _entries({"__proto__": reply, "constructor": "", "first": "reply"})
        response = self.client.put(self.url, json=self.payload(entries=entries, data={"nickname": "after"}))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ok")
        editor = response.json()["keyword_reply_editor"]
        self.assertEqual(editor["entries"], entries)
        self.assertNotEqual(editor["baseline"], initial["baseline"])
        self.assertEqual(editor, self.client.get(self.url).json()["keyword_reply_editor"])
        self.assertEqual(self.raw()["keyword_replies"]["__proto__"], reply)
        self.assertEqual(self.raw()["nickname"], "after")

    def test_missing_and_identity_mismatch_do_not_offer_fake_editor(self):
        missing = "/api/bots/bot_missing/config"
        self.assertEqual(self.client.get(missing).status_code, 404)
        body = self.payload(entries=[])
        self.assertEqual(self.client.put(missing, json=body).status_code, 404)
        self.assertFalse((self.root / "bots/bot_missing").exists())
        self.seed({}, bot_id="other")
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.assertEqual(self.client.put(self.url, json=body).status_code, 400)

    def test_get_unreadable_config_returns_safe_503_without_writing_or_publishing(self):
        instance = BotInstance(self.bot.bot_id, None, self.bot)
        self.bots._bots[self.bot.bot_id] = instance
        invalid_configs = (
            b'{"nickname": "PRIVATE_TEST_VALUE",',
            b'\xff\xfe invalid utf-8 PRIVATE_TEST_VALUE',
            b'["PRIVATE_TEST_VALUE"]',
            b'{"persona": {"private": "PRIVATE_TEST_VALUE"}}',
            b'{"touch_replies": 123, "nickname": "PRIVATE_TEST_VALUE"}',
        )
        for content in invalid_configs:
            with self.subTest(content=content):
                self.path.write_bytes(content)
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 503, response.text)
                detail = response.json()["detail"]
                self.assertEqual(detail["field"], "config")
                self.assertIn("配置加载失败", detail["message"])
                self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
                self.assertNotIn(str(self.path), response.text)
                self.assertNotIn("keyword_reply_editor", response.json())
                self.assertEqual(self.path.read_bytes(), content)
                self.assertIs(instance.config, self.bot)

    def test_get_io_failure_is_503_and_retry_can_read_original_config(self):
        old_bytes = self.path.read_bytes()
        with patch("mohobot.models.config.BotConfig.load", side_effect=PermissionError("PRIVATE_TEST_VALUE")):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["detail"]["field"], "config")
        self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)
        recovered = self.client.get(self.url)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertTrue(recovered.json()["keyword_reply_editor"]["editable"])

    def test_get_stat_failure_is_safe_503_and_retry_can_read_original_config(self):
        old_bytes = self.path.read_bytes()
        real_is_file = Path.is_file
        for failure in (PermissionError("PRIVATE_TEST_VALUE"), OSError(5, "PRIVATE_TEST_VALUE")):
            def inaccessible(path):
                if path == self.path:
                    raise failure
                return real_is_file(path)

            with self.subTest(error=type(failure).__name__), patch.object(Path, "is_file", new=inaccessible):
                response = self.client.get(self.url)
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json()["detail"]["field"], "config")
            self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
            self.assertNotIn(str(self.path), response.text)
            self.assertEqual(self.path.read_bytes(), old_bytes)
        recovered = self.client.get(self.url)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertTrue(recovered.json()["keyword_reply_editor"]["editable"])

    def test_legacy_write_invalidates_new_editor_baseline_without_breaking_compatibility(self):
        self.seed({"first": "original", "second": "reply"})
        stale = self.payload(entries=_entries({"first": "stale draft"}), data={"nickname": "must not save"})
        legacy = {"second": "legacy reply", "first": "legacy edit"}
        response = self.client.put(self.url, json={"data": {"keyword_replies": legacy}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(list(self.raw()["keyword_replies"]), list(legacy))
        latest = self.path.read_bytes()
        conflict = self.client.put(self.url, json=stale)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"]["field"], "keyword_reply_baseline")
        self.assertEqual(self.path.read_bytes(), latest)
        fresh = self.client.get(self.url).json()["keyword_reply_editor"]
        self.assertEqual(fresh["entries"], _entries(legacy))
        self.assertNotEqual(fresh["baseline"], stale["keyword_reply_baseline"])

    def test_null_partial_type_and_row_errors_are_400_with_field(self):
        baseline = self.client.get(self.url).json()["keyword_reply_editor"]["baseline"]
        cases = [
            ({"keyword_reply_entries": []}, "keyword_reply_baseline", None),
            ({"keyword_reply_baseline": baseline}, "keyword_reply_entries", None),
            ({"keyword_reply_entries": None, "keyword_reply_baseline": baseline}, "keyword_reply_entries", None),
            ({"keyword_reply_entries": [], "keyword_reply_baseline": None}, "keyword_reply_baseline", None),
            ({"keyword_reply_entries": None, "keyword_reply_baseline": None}, "keyword_reply_entries", None),
            ({"keyword_reply_entries": {}, "keyword_reply_baseline": baseline}, "keyword_reply_entries", None),
            ({"keyword_reply_entries": [], "keyword_reply_baseline": 7}, "keyword_reply_baseline", None),
            ({"keyword_reply_entries": [], "keyword_reply_baseline": "bad"}, "keyword_reply_baseline", None),
            ({"keyword_reply_entries": [None], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 1),
            ({"keyword_reply_entries": [{"keyword": 1, "reply": "a"}], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 1),
            ({"keyword_reply_entries": [{"keyword": "a", "reply": False}], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 1),
            ({"keyword_reply_entries": [{"keyword": "a"}], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 1),
            ({"keyword_reply_entries": [{"keyword": "a", "reply": "x", "extra": 1}], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 1),
            ({"keyword_reply_entries": _entries({"ok": "x", "  ": "y"}), "keyword_reply_baseline": baseline}, "keyword_reply_entries", 2),
            ({"keyword_reply_entries": [{"keyword": "a", "reply": "x"}, {"keyword": "a", "reply": "y"}], "keyword_reply_baseline": baseline}, "keyword_reply_entries", 2),
        ]
        old_bytes = self.path.read_bytes()
        for fields, expected_field, row in cases:
            with self.subTest(fields=fields):
                response = self.client.put(self.url, json={"data": {"nickname": "must not save"}, **fields})
                self.assertEqual(response.status_code, 400, response.text)
                detail = response.json()["detail"]
                self.assertEqual(detail["field"], expected_field)
                self.assertTrue(detail["message"])
                self.assertEqual(detail.get("row"), row)
                self.assertEqual(set(detail) - {"message", "field", "row"}, set())
                self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertEqual(self.client.put(self.url, json={"keyword_reply_entries": [], "keyword_reply_baseline": baseline}).status_code, 422)

    def test_mixed_legacy_keywords_rejected_with_atomic_ordinary_patch(self):
        body = self.payload(entries=[], data={"nickname": "no", "keyword_replies": {}})
        old_bytes = self.path.read_bytes()
        response = self.client.put(self.url, json=body)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["field"], "keyword_reply_entries")
        self.assertEqual(self.path.read_bytes(), old_bytes)

    def test_changed_content_order_and_cross_bot_tokens_are_409(self):
        mapping = {"a": "first", "b": "second"}
        for changed in ({"a": "changed", "b": "second"}, {"b": "second", "a": "first"}):
            with self.subTest(changed=changed):
                self.seed(mapping)
                body = self.payload(data={"nickname": "must not save"})
                self.seed(changed)
                old_bytes = self.path.read_bytes()
                response = self.client.put(self.url, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["field"], "keyword_reply_baseline")
                self.assertEqual(self.path.read_bytes(), old_bytes)
        self.seed(mapping)
        body = self.payload(baseline=keyword_reply_baseline("bot_999", mapping))
        self.assertEqual(self.client.put(self.url, json=body).status_code, 409)

    def test_malformed_values_read_only_and_ordinary_saves_preserve_them(self):
        for bad in (None, [], "legacy", {"bad": 1}, {"bad": {"nested": "old"}}):
            with self.subTest(bad=bad):
                self.seed(bad, nickname="before", future={"keep": 1})
                old_bytes = self.path.read_bytes()
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["keyword_replies"], bad)
                self.assertFalse(body["keyword_reply_editor"]["editable"])
                self.assertTrue(body["keyword_reply_editor"]["message"])
                self.assertEqual(self.path.read_bytes(), old_bytes)
                response = self.client.put(self.url, json={"data": {"nickname": "after"}})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.raw()["keyword_replies"], bad)
                self.assertEqual(self.raw()["future"], {"keep": 1})
                after = self.path.read_bytes()
                response = self.client.put(self.url, json={"data": {"nickname": "no"}, "keyword_reply_entries": [], "keyword_reply_baseline": body["keyword_reply_editor"]["baseline"]})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(self.path.read_bytes(), after)

    def test_service_absence_read_only_503_and_legacy_save_works(self):
        body = self.payload(entries=_entries({"new": "reply"}))
        self.panel._persona_service = None
        view = self.client.get(self.url).json()["keyword_reply_editor"]
        self.assertFalse(view["editable"])
        self.assertIn("安全保存", view["message"])
        old_bytes = self.path.read_bytes()
        response = self.client.put(self.url, json=body)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)
        response = self.client.put(self.url, json={"data": {"nickname": "legacy"}})
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(self.raw()["nickname"], "legacy")

    def test_legacy_service_delegation_keeps_exact_two_argument_signature(self):
        class LegacyPersonaService:
            def __init__(self):
                self.calls = []

            async def update_bot_config(self, bot_id, data):
                self.calls.append((bot_id, data))
                return SimpleNamespace()

        legacy = LegacyPersonaService()
        self.panel._persona_service = legacy
        with patch("mohobot.models.config.BotConfig.load", side_effect=AssertionError("legacy route must delegate")):
            response = self.client.put(self.url, json={"data": {"nickname": "legacy"}})
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(legacy.calls, [(self.bot.bot_id, {"nickname": "legacy"})])


def test_keyword_editor_suite():
    """Expose the unittest suites to the repository's module-level test runner."""
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(case)
        for case in (KeywordEditorHelperTests, KeywordEditorServiceTests, KeywordEditorAPITests)
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise AssertionError(f"Keyword editor suite failed: {len(result.failures)} failures, {len(result.errors)} errors")


if __name__ == "__main__":
    test_keyword_editor_suite()
