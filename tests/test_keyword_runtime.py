"""Offline K1 regressions: strict activation, file transactions, authenticated ASGI.

All stores live in temporary directories. No real accounts, listeners or LLMs.
"""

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

from httpx import ASGITransport, AsyncClient

from mohobot.bot_manager import BotInstance, BotManager
from mohobot.context_manager import ContextManager
from mohobot.file_store import _get_lock
from mohobot.models.config import BotConfig
from mohobot.persona_service import (
    DEFAULT_PERSONA_ID,
    BotConfigNotFoundError,
    PersonaService,
)
from mohobot.services.keyword_editor import (
    KeywordReplyConflictError,
    KeywordReplyEditorError,
    keyword_reply_baseline,
)
from mohobot.services.keyword_runtime import (
    KeywordReplyRuntime,
    build_keyword_reply_runtime,
    keyword_runtime_baseline,
    validate_active_keyword_replies,
    validate_keyword_reply_activation,
)
from mohobot.web_panel.app import WebPanel

_MISSING = object()


def _entries(rules):
    return [{"keyword": key, "reply": value} for key, value in rules.items()]


def _invalid_activations(baseline):
    good = {"version": 1, "enabled": True, "baseline": baseline}
    cases = [None, False, [], "activation", {}, {**good, "extra": 1}]
    cases.extend({key: value for key, value in good.items() if key != missing} for missing in good)
    cases.extend({**good, "version": value} for value in (True, False, None, "1", 1.0, 0, 2))
    cases.extend({**good, "enabled": value} for value in (None, 0, 1, 1.0, "true", "false", [], {}))
    cases.extend({**good, "baseline": value} for value in (
        None, 1, True, "", "bad", "v1:" + "0" * 64,
        "runtime-v1:" + "0" * 63, "runtime-v1:" + "0" * 65,
        "runtime-v1:" + "A" * 64, baseline + "\n",
    ))
    return cases


class _ObservedLock:
    """Signal the exact file-lock attempt, while retaining the real path lock."""

    def __init__(self, lock, reached):
        self.lock = lock
        self.reached = reached

    async def __aenter__(self):
        self.reached.set()
        return await self.lock.__aenter__()

    async def __aexit__(self, *args):
        return await self.lock.__aexit__(*args)


class _RuntimeFiles:
    def make_files(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="keyword-runtime-offline-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bots = BotManager(self.tmp.name)
        self.contexts = ContextManager(self.tmp.name, trim_at_rounds=1000)
        self.service = PersonaService(self.tmp.name, self.bots, self.contexts)

    def make_bot(self):
        self.bot = self.bots.create_bot("before")
        self.bot_id = self.bot.bot_id
        self.path = self.bots._bot_config_path(self.bot_id)
        self.instance = BotInstance(self.bot_id, None, self.bot)
        self.bots._bots[self.bot_id] = self.instance
        self.runtime = KeywordReplyRuntime(self.bots)

    def raw(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seed(self, rules, stored_enabled=_MISSING, **fields):
        raw = self.raw()
        raw.update(fields)
        raw["keyword_replies"] = copy.deepcopy(rules)
        if stored_enabled is _MISSING:
            raw.pop("keyword_replies_enabled", None)
        else:
            raw["keyword_replies_enabled"] = copy.deepcopy(stored_enabled)
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return raw

    def publish(self):
        cfg = BotConfig.load(self.path)
        self.instance.config = cfg
        return cfg

    def activation(self, enabled, baseline=None):
        raw = self.raw()
        return {
            "version": 1,
            "enabled": enabled,
            "baseline": baseline if baseline is not None else keyword_runtime_baseline(
                self.bot_id, raw.get("keyword_replies", {}), raw.get("keyword_replies_enabled", False),
            ),
        }

    def editor_options(self, rules):
        return {
            "keyword_reply_entries": _entries(rules),
            "keyword_reply_baseline": keyword_reply_baseline(self.bot_id, self.raw().get("keyword_replies", {})),
        }

    def observe_path_lock(self, reached, lock):
        path_key = str(self.path.absolute())
        return patch(
            "mohobot.persona_service._get_lock",
            side_effect=lambda key: _ObservedLock(lock, reached) if key == path_key else _get_lock(key),
        )


class KeywordRuntimeHelperTests(unittest.TestCase):
    def test_config_new_and_legacy_values_load_only_literal_true(self):
        self.assertIs(BotConfig().keyword_replies_enabled, False)
        self.assertIs(BotConfig().to_dict()["keyword_replies_enabled"], False)
        with tempfile.TemporaryDirectory(prefix="keyword-runtime-config-") as directory:
            path = Path(directory) / "config.json"
            BotConfig(bot_id="bot_001").save(path)
            self.assertIs(json.loads(path.read_text(encoding="utf-8"))["keyword_replies_enabled"], False)
            for stored in (_MISSING, False, True, "true", "false", 1, 0, 1.0, None, [], {}):
                with self.subTest(stored=stored):
                    raw = {"bot_id": "bot_001", "keyword_replies": {"saved": "reply"}}
                    if stored is not _MISSING:
                        raw["keyword_replies_enabled"] = stored
                    path.write_text(json.dumps(raw), encoding="utf-8")
                    before = path.read_bytes()
                    loaded = BotConfig.load(path)
                    self.assertIs(loaded.keyword_replies_enabled, stored is True)
                    self.assertEqual(path.read_bytes(), before)
                    loaded.nickname = "unrelated update"
                    loaded.save(path, preserve_keyword_replies_enabled=True)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    if stored is _MISSING:
                        self.assertNotIn("keyword_replies_enabled", saved)
                    else:
                        self.assertEqual(saved["keyword_replies_enabled"], stored)
                        self.assertIs(type(saved["keyword_replies_enabled"]), type(stored))

    def test_runtime_baseline_binds_bot_content_order_and_strict_stored_state(self):
        rules = {"10": "ten", "2": "two", "__proto__": "\n[CQ:at,qq=1]"}
        baseline = keyword_runtime_baseline("bot_001", rules)
        self.assertRegex(baseline, r"^runtime-v1:[0-9a-f]{64}$")
        self.assertEqual(baseline, keyword_runtime_baseline("bot_001", rules, False))
        for bot_id, changed, enabled in (
            ("bot_002", rules, False),
            ("bot_001", dict(reversed(list(rules.items()))), False),
            ("bot_001", {**rules, "10": "changed"}, False),
            ("bot_001", rules, True),
        ):
            self.assertNotEqual(baseline, keyword_runtime_baseline(bot_id, changed, enabled))
        malformed = [None, "false", "true", 0, 1, 0.0, [], {}]
        tokens = [keyword_runtime_baseline("bot_001", rules, value) for value in malformed]
        self.assertNotIn(baseline, tokens)
        self.assertEqual(len(set(tokens)), len(tokens))
        with patch("mohobot.services.keyword_runtime.RUNTIME_VERSION", 2):
            self.assertNotEqual(baseline, keyword_runtime_baseline("bot_001", rules, False))

    def test_activation_shape_version_boolean_and_token_are_strict(self):
        baseline = keyword_runtime_baseline("bot_001", {})
        for enabled in (True, False):
            self.assertIs(validate_keyword_reply_activation({"version": 1, "enabled": enabled, "baseline": baseline}), enabled)
        for activation in _invalid_activations(baseline):
            with self.subTest(activation=activation), self.assertRaises(KeywordReplyEditorError) as caught:
                validate_keyword_reply_activation(activation)
            self.assertEqual(caught.exception.detail["field"], "keyword_reply_activation")
            self.assertTrue(caught.exception.detail["message"])

    def test_active_candidate_validation_reports_rows_without_rewriting(self):
        for rules, row in (
            (None, None), ([], None), ("legacy", None), ({1: "bad"}, None),
            ({"bad": 1}, None), ({"bad": None}, None), ({"ok": "x", " \t\n": "y"}, 2),
            ({"Foo": "one", "foo": "two"}, 2), ({"İ": "one", "i\u0307": "two"}, 2),
        ):
            before = copy.deepcopy(rules)
            with self.subTest(rules=rules), self.assertRaises(KeywordReplyEditorError) as caught:
                validate_active_keyword_replies(rules)
            self.assertEqual(caught.exception.detail["field"], "keyword_reply_entries")
            self.assertEqual(caught.exception.detail.get("row"), row)
            self.assertEqual(rules, before)
        for rules in ({}, {"0": "", " Foo ": " spaces\n", "foo": "other"}, {"Straße": "one", "STRASSE": "two"}):
            self.assertIsNone(validate_active_keyword_replies(rules))

    def test_current_config_rejects_unknown_unbound_stale_and_foreign_identity(self):
        cfg = BotConfig(bot_id="bot_001", keyword_replies={"a": "b"}, keyword_replies_enabled=True)
        instance = BotInstance(cfg.bot_id, None, cfg)
        manager = SimpleNamespace(get=lambda bot_id: instance if bot_id == cfg.bot_id else None)
        runtime = KeywordReplyRuntime(manager)
        self.assertIs(runtime.current_config(cfg.bot_id), cfg)
        self.assertIsNone(runtime.current_config("bot_missing"))
        instance.bound = False
        self.assertIsNone(runtime.current_config(cfg.bot_id))
        instance.bound = True
        instance.stale = True
        self.assertIsNone(runtime.current_config(cfg.bot_id))
        instance.stale = False
        instance.config = BotConfig(bot_id="other")
        self.assertIsNone(runtime.current_config(cfg.bot_id))

    def test_runtime_view_state_matrix_and_safe_messages(self):
        good = BotConfig(bot_id="bot_001", keyword_replies={"hello": "reply"}, keyword_replies_enabled=True)
        invalid = BotConfig(bot_id="bot_001", keyword_replies={" ": "PRIVATE_TEST_VALUE"}, keyword_replies_enabled=True)
        cases = [
            (good, True, False, good, "unavailable", False),
            (good, "true", True, good, "invalid", False),
            (BotConfig(bot_id="bot_001"), False, True, None, "disabled", False),
            (good, True, True, None, "offline", False),
            (BotConfig(bot_id="bot_001", enabled=False), True, True, None, "bot_disabled", False),
            (invalid, True, True, invalid, "invalid", False),
            (good, True, True, BotConfig(bot_id="bot_001"), "pending_reload", False),
            (good, True, True, good, "active", True),
        ]
        empty = BotConfig(bot_id="bot_001", keyword_replies_enabled=True)
        cases.append((empty, True, True, empty, "empty", True))
        for cfg, raw_enabled, supported, live, status, applied in cases:
            with self.subTest(status=status):
                view = build_keyword_reply_runtime(cfg.bot_id, cfg, raw_enabled, supported=supported, current_config=live)
                self.assertEqual(view["version"], 1)
                self.assertIs(view["supported"], supported)
                self.assertIs(view["enabled"], raw_enabled is True)
                self.assertEqual(view["status"], status)
                self.assertIs(view["applied"], applied)
                self.assertTrue(view["message"])
                if status == "unavailable":
                    self.assertIn("无法修改启用状态", view["message"])
                self.assertNotIn("PRIVATE_TEST_VALUE", json.dumps(view))

    def test_disabled_disk_with_enabled_live_snapshot_is_pending_reload(self):
        disk = BotConfig(bot_id="bot_001", keyword_replies={"a": "reply"})
        live = copy.deepcopy(disk)
        live.keyword_replies_enabled = True
        view = build_keyword_reply_runtime(disk.bot_id, disk, False, supported=True, current_config=live)
        self.assertEqual(view["status"], "pending_reload")
        self.assertIs(view["enabled"], False)
        self.assertIs(view["applied"], False)


class KeywordRuntimeServiceTests(_RuntimeFiles, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.make_files()
        await self.service.startup()
        self.make_bot()

    async def test_unrelated_save_preserves_missing_or_malformed_switch_and_legacy_rules(self):
        for enabled in (_MISSING, False, True, "true", "false", 1, 0, None, [], {}):
            with self.subTest(enabled=enabled):
                self.seed({" ": "legacy", "Foo": "one", "foo": "two"}, enabled, nickname="before", future={"keep": [1, 2]})
                old_bytes = self.path.read_bytes()
                with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
                    await self.service.update_bot_config(self.bot_id, {"nickname": "before"})
                self.assertEqual(self.path.read_bytes(), old_bytes)
                cfg = await self.service.update_bot_config(self.bot_id, {"nickname": "after"})
                raw = self.raw()
                self.assertIs(cfg.keyword_replies_enabled, enabled is True)
                if enabled is _MISSING:
                    self.assertNotIn("keyword_replies_enabled", raw)
                else:
                    self.assertEqual(raw["keyword_replies_enabled"], enabled)
                    self.assertIs(type(raw["keyword_replies_enabled"]), type(enabled))
                self.assertEqual(raw["keyword_replies"], {" ": "legacy", "Foo": "one", "foo": "two"})
                self.assertEqual(raw["future"], {"keep": [1, 2]})

    async def test_save_snapshot_preserves_raw_switch_for_rule_edits_and_noops(self):
        for enabled in (_MISSING, False, True, "true", "false", 1, 0, None, [], {"old": [1]}):
            with self.subTest(enabled=enabled):
                self.seed({"old": "reply"}, enabled)
                snapshot = await self.service.update_bot_config_with_snapshot(
                    self.bot_id, {}, **self.editor_options({"new": "reply"}),
                )
                expected = False if enabled is _MISSING else enabled
                self.assertIs(snapshot.config, self.instance.config)
                self.assertIs(snapshot.config.keyword_replies_enabled, enabled is True)
                self.assertEqual(snapshot.stored_keyword_replies_enabled, expected)
                self.assertIs(type(snapshot.stored_keyword_replies_enabled), type(expected))
                saved = self.path.read_bytes()
                with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
                    noop = await self.service.update_bot_config_with_snapshot(self.bot_id, {})
                    legacy = await self.service.update_bot_config(self.bot_id, {})
                self.assertEqual(noop.stored_keyword_replies_enabled, expected)
                self.assertIs(type(noop.stored_keyword_replies_enabled), type(expected))
                self.assertIsInstance(legacy, BotConfig)
                self.assertIs(legacy, self.instance.config)
                self.assertEqual(self.path.read_bytes(), saved)
                if enabled is _MISSING:
                    self.assertNotIn("keyword_replies_enabled", self.raw())
                else:
                    self.assertEqual(self.raw()["keyword_replies_enabled"], enabled)
                    self.assertIs(type(self.raw()["keyword_replies_enabled"]), type(enabled))

    async def test_activation_protocol_errors_reject_entire_patch(self):
        self.seed({"old": "reply"}, False)
        old_bytes = self.path.read_bytes()
        for activation in _invalid_activations(self.activation(True)["baseline"]):
            with self.subTest(activation=activation), self.assertRaises(KeywordReplyEditorError):
                await self.service.update_bot_config(self.bot_id, {"nickname": "must not save"}, keyword_reply_activation=activation)
            self.assertEqual(self.path.read_bytes(), old_bytes)
            self.assertIs(self.instance.config, self.bot)
        with self.assertRaises(KeywordReplyEditorError):
            await self.service.update_bot_config(self.bot_id, {"keyword_replies_enabled": True, "nickname": "bypass"})
        self.assertEqual(self.path.read_bytes(), old_bytes)

    async def test_enable_edit_reorder_disable_and_empty_publish_current_snapshot(self):
        self.seed({"10": "ten", "2": "two"})
        enabled = await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(True))
        self.assertIs(self.instance.config, enabled)
        self.assertIs(self.raw()["keyword_replies_enabled"], True)
        self.assertEqual(self.runtime.view(self.bot_id, enabled, True)["status"], "active")
        changed = {"2": "new\n[CQ:at,qq=1]", "10": "ten"}
        updated = await self.service.update_bot_config(
            self.bot_id, {"nickname": "after"}, keyword_reply_activation=self.activation(True), **self.editor_options(changed),
        )
        self.assertEqual(list(updated.keyword_replies.items()), list(changed.items()))
        self.assertIs(self.runtime.current_config(self.bot_id), updated)
        closed = await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(False))
        self.assertEqual(closed.keyword_replies, changed)
        self.assertIs(closed.keyword_replies_enabled, False)
        empty = await self.service.update_bot_config(
            self.bot_id, {}, keyword_reply_activation=self.activation(True), **self.editor_options({}),
        )
        self.assertEqual(empty.keyword_replies, {})
        self.assertEqual(self.runtime.view(self.bot_id, empty, True)["status"], "empty")

    async def test_enable_invalid_candidate_is_atomic_and_close_always_preserves_rules(self):
        for rules in (None, [], "legacy", {"bad": 7}, {" \n": "legacy"}, {"Foo": "one", "foo": "two"}):
            with self.subTest(rules=rules):
                self.seed(rules, False, nickname="before")
                old_bytes = self.path.read_bytes()
                published = self.instance.config
                with self.assertRaises(KeywordReplyEditorError):
                    await self.service.update_bot_config(self.bot_id, {"nickname": "no"}, keyword_reply_activation=self.activation(True))
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, published)
                self.seed(rules, True)
                cfg = await self.service.update_bot_config(self.bot_id, {"nickname": "closed"}, keyword_reply_activation=self.activation(False))
                self.assertIs(cfg.keyword_replies_enabled, False)
                self.assertEqual(self.raw()["keyword_replies"], rules)
                self.assertEqual(self.raw()["nickname"], "closed")

    async def test_active_legacy_and_v1_invalid_rule_edits_do_not_partially_save_nickname(self):
        for rules in (None, [], "legacy", {"bad": 7}, {" ": "reply"}, {"Foo": "one", "foo": "two"}):
            with self.subTest(rules=rules):
                self.seed({"valid": "reply"}, True, nickname="before")
                old_bytes = self.path.read_bytes()
                published = self.instance.config
                with self.assertRaises(KeywordReplyEditorError):
                    await self.service.update_bot_config(self.bot_id, {"keyword_replies": rules, "nickname": "no"})
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, published)
        for rules in ({" ": "old"}, {"Foo": "old", "foo": "old"}):
            self.seed(rules, True, nickname="before")
            changed = dict.fromkeys(rules, "edited")
            old_bytes = self.path.read_bytes()
            with self.assertRaises(KeywordReplyEditorError):
                await self.service.update_bot_config(self.bot_id, {"nickname": "no"}, **self.editor_options(changed))
            self.assertEqual(self.path.read_bytes(), old_bytes)
            closed = await self.service.update_bot_config(
                self.bot_id, {}, keyword_reply_activation=self.activation(False), **self.editor_options(changed),
            )
            self.assertIs(closed.keyword_replies_enabled, False)
            self.assertEqual(closed.keyword_replies, changed)

    async def test_v1_and_dictionary_clients_keep_latest_stored_switch_when_omitted(self):
        for enabled in (_MISSING, False, True, "true", None):
            with self.subTest(enabled=enabled):
                self.seed({"first": "old"}, enabled)
                self.instance.config.keyword_replies_enabled = enabled is not True
                baseline = self.activation(False)["baseline"]
                await self.service.update_bot_config(self.bot_id, {}, **self.editor_options({"second": "v1"}))
                await self.service.update_bot_config(self.bot_id, {"keyword_replies": {"third": "legacy"}})
                raw = self.raw()
                if enabled is _MISSING:
                    self.assertNotIn("keyword_replies_enabled", raw)
                else:
                    self.assertIs(type(raw["keyword_replies_enabled"]), type(enabled))
                    self.assertEqual(raw["keyword_replies_enabled"], enabled)
                self.assertNotEqual(self.activation(False)["baseline"], baseline)
                self.assertIs(self.instance.config.keyword_replies_enabled, enabled is True)

    async def test_rule_order_or_switch_competing_at_real_file_lock_conflicts_whole_patch(self):
        original = {"a": "first", "b": "second"}
        for changed_rules, changed_enabled in (
            ({"a": "competing", "b": "second"}, False),
            ({"b": "second", "a": "first"}, False),
            (original, True), (original, None),
        ):
            with self.subTest(rules=changed_rules, enabled=changed_enabled):
                self.seed(original, False, nickname="before")
                options = self.editor_options({"a": "local"})
                options["keyword_reply_activation"] = self.activation(True)
                published = self.instance.config
                reached = asyncio.Event()
                lock = _get_lock(str(self.path.absolute()))
                with self.observe_path_lock(reached, lock):
                    async with lock:
                        saving = asyncio.create_task(self.service.update_bot_config(self.bot_id, {"nickname": "local"}, **options))
                        await asyncio.wait_for(reached.wait(), 2)
                        self.assertFalse(saving.done())
                        self.assertTrue(self.service.lock.locked())
                        self.seed(changed_rules, changed_enabled, nickname="competing")
                        competing_bytes = self.path.read_bytes()
                    with self.assertRaises(KeywordReplyConflictError) as caught:
                        await asyncio.wait_for(saving, 2)
                self.assertEqual(caught.exception.detail["field"], "keyword_reply_activation")
                self.assertEqual(self.path.read_bytes(), competing_bytes)
                self.assertIs(self.instance.config, published)

    async def test_unrelated_competing_save_preserves_nickname_and_unknown_fields(self):
        self.seed({"a": "old"}, False, nickname="before", future={"old": True})
        activation = self.activation(True)
        reached = asyncio.Event()
        lock = _get_lock(str(self.path.absolute()))
        with self.observe_path_lock(reached, lock):
            async with lock:
                saving = asyncio.create_task(self.service.update_bot_config(self.bot_id, {"command_prefix": "!"}, keyword_reply_activation=activation))
                await asyncio.wait_for(reached.wait(), 2)
                self.seed({"a": "old"}, False, nickname="competing", future={"latest": [1, 2]})
            cfg = await asyncio.wait_for(saving, 2)
        self.assertEqual(cfg.nickname, "competing")
        self.assertEqual(cfg.command_prefix, "!")
        self.assertIs(cfg.keyword_replies_enabled, True)
        self.assertEqual(self.raw()["future"], {"latest": [1, 2]})
        baseline = self.activation(True)["baseline"]
        await self.service.update_bot_config(self.bot_id, {"nickname": "ordinary"})
        self.assertEqual(self.activation(True)["baseline"], baseline)

    async def test_activation_reads_only_after_partial_writer_releases_path_lock(self):
        raw = self.seed({"a": "old"}, False)
        activation = self.activation(True)
        reached = asyncio.Event()
        lock = _get_lock(str(self.path.absolute()))
        with self.observe_path_lock(reached, lock):
            async with lock:
                self.path.write_text('{"bot_id":', encoding="utf-8")
                saving = asyncio.create_task(self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=activation))
                try:
                    await asyncio.wait_for(reached.wait(), 2)
                    self.assertFalse(saving.done())
                finally:
                    raw["keyword_replies_enabled"] = True
                    self.path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(KeywordReplyConflictError):
                await asyncio.wait_for(saving, 2)
        self.assertEqual(self.raw(), raw)
        self.assertIs(self.instance.config, self.bot)

    async def test_atomic_write_failures_and_cancellation_cleanup_without_publish(self):
        self.seed({"old": "reply"}, False)
        old_bytes = self.path.read_bytes()
        for target, failure in (
            ("os.replace", OSError("PRIVATE_TEST_VALUE")),
            ("os.fsync", OSError("PRIVATE_TEST_VALUE")),
            ("tempfile.mkstemp", OSError("PRIVATE_TEST_VALUE")),
            ("os.fsync", asyncio.CancelledError()),
            ("os.replace", asyncio.CancelledError()),
        ):
            with self.subTest(target=target, failure=type(failure).__name__):
                with patch("mohobot.persona_service." + target, side_effect=failure):
                    with self.assertRaises(type(failure)):
                        await self.service.update_bot_config(
                            self.bot_id, {"nickname": "no"}, keyword_reply_activation=self.activation(True),
                            **self.editor_options({"new": "reply"}),
                        )
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)
                self.assertEqual(list(self.path.parent.glob(".personas-*.tmp")), [])
                self.assertFalse(self.service.lock.locked())
        retry = await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(True))
        self.assertIs(retry.keyword_replies_enabled, True)

    async def test_cancellation_waiting_for_path_lock_leaves_no_write_and_allows_retry(self):
        self.seed({"a": "reply"}, False)
        activation = self.activation(True)
        old_bytes = self.path.read_bytes()
        reached = asyncio.Event()
        lock = _get_lock(str(self.path.absolute()))
        with self.observe_path_lock(reached, lock):
            async with lock:
                saving = asyncio.create_task(self.service.update_bot_config(self.bot_id, {"nickname": "no"}, keyword_reply_activation=activation))
                await asyncio.wait_for(reached.wait(), 2)
                saving.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(saving, 2)
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)
                self.assertFalse(self.service.lock.locked())
        retry = await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=activation)
        self.assertIs(retry.keyword_replies_enabled, True)

    async def test_sparse_noop_does_not_insert_defaults_and_republishes_disk_snapshot(self):
        sparse = {"bot_id": self.bot_id, "persona_id": DEFAULT_PERSONA_ID, "future": {"keep": True}}
        self.path.write_text(json.dumps(sparse, separators=(",", ":")), encoding="utf-8")
        old_bytes = self.path.read_bytes()
        self.instance.config.keyword_replies_enabled = True
        with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
            cfg = await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(False))
            await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(False), **self.editor_options({}))
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertEqual(self.raw(), sparse)
        self.assertIs(cfg.keyword_replies_enabled, False)
        self.assertIs(self.instance.config.keyword_replies_enabled, False)

    async def test_explicit_close_repairs_malformed_switch_then_becomes_noop(self):
        for stored in (None, "true", "false", 0, 1, 1.0, [], {}):
            with self.subTest(stored=stored):
                self.seed({"bad": 7}, stored, nickname="before")
                before = self.path.read_bytes()
                cfg = await self.service.update_bot_config(
                    self.bot_id, {}, keyword_reply_activation=self.activation(False),
                )
                self.assertIs(cfg.keyword_replies_enabled, False)
                self.assertIs(self.raw()["keyword_replies_enabled"], False)
                self.assertEqual(self.raw()["keyword_replies"], {"bad": 7})
                self.assertNotEqual(self.path.read_bytes(), before)
                after = self.path.read_bytes()
                with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
                    await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(False))
                self.assertEqual(self.path.read_bytes(), after)

    async def test_identity_missing_persona_and_foreign_baselines_reject_all_fields(self):
        self.seed({"a": "old"}, False)
        other = self.bots.create_bot("other")
        other_path = self.bots._bot_config_path(other.bot_id)
        other_bytes = other_path.read_bytes()
        old_bytes = self.path.read_bytes()
        for data in ({"bot_id": other.bot_id}, {"persona": "legacy"}, {"persona_id": "missing", "nickname": "no"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                await self.service.update_bot_config(self.bot_id, data, keyword_reply_activation=self.activation(True))
            self.assertEqual(self.path.read_bytes(), old_bytes)
        token = keyword_runtime_baseline(other.bot_id, {"a": "old"}, False)
        with self.assertRaises(KeywordReplyConflictError):
            await self.service.update_bot_config(self.bot_id, {"nickname": "no"}, keyword_reply_activation=self.activation(True, token))
        with self.assertRaises(BotConfigNotFoundError):
            await self.service.update_bot_config("bot_missing", {}, keyword_reply_activation=self.activation(True))
        self.assertFalse((self.root / "bots/bot_missing").exists())
        self.seed({"a": "old"}, False, bot_id=other.bot_id)
        wrong_identity = self.path.read_bytes()
        with self.assertRaises(ValueError):
            await self.service.update_bot_config(self.bot_id, {}, keyword_reply_activation=self.activation(True))
        self.assertEqual(self.path.read_bytes(), wrong_identity)
        self.assertEqual(other_path.read_bytes(), other_bytes)
        self.assertIs(self.instance.config, self.bot)


class KeywordRuntimeAPITests(_RuntimeFiles, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.make_files()
        await self.service.startup()
        self.make_bot()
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
            keyword_runtime=self.runtime,
        )
        self.panel._tokens["offline-token"] = time.time() + 60
        self.client = AsyncClient(
            transport=ASGITransport(app=self.panel._app, raise_app_exceptions=False),
            base_url="http://offline.test",
            headers={"Authorization": "Bearer offline-token"},
        )
        self.addAsyncCleanup(self.client.aclose)
        self.url = f"/api/bots/{self.bot_id}/config"

    async def get_body(self):
        response = await self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_authentication_required_for_runtime_get_and_put(self):
        self.seed({"a": "reply"}, False)
        old_bytes = self.path.read_bytes()
        body = {"data": {"nickname": "no"}, "keyword_reply_activation": self.activation(True)}
        self.client.headers.clear()
        for method, payload in (("GET", None), ("PUT", body)):
            response = await self.client.request(method, self.url, json=payload)
            self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertIs(self.instance.config, self.bot)

    async def test_get_all_runtime_states_uses_disk_and_current_live_snapshot(self):
        for rules, enabled, bot_enabled, online, live_enabled, expected, applied in (
            ({"a": "reply"}, False, True, True, False, "disabled", False),
            ({"a": "reply"}, True, True, False, True, "offline", False),
            ({"a": "reply"}, True, False, True, True, "bot_disabled", False),
            ({"a": "reply"}, "true", True, True, False, "invalid", False),
            ({" ": "PRIVATE_TEST_VALUE"}, True, True, True, True, "invalid", False),
            ({}, True, True, True, True, "empty", True),
            ({"a": "reply"}, True, True, True, True, "active", True),
            ({"a": "reply"}, True, True, True, False, "pending_reload", False),
        ):
            with self.subTest(status=expected):
                self.seed(rules, enabled, enabled=bot_enabled)
                self.publish().keyword_replies_enabled = live_enabled
                if online:
                    self.bots._bots[self.bot_id] = self.instance
                else:
                    self.bots._bots.pop(self.bot_id, None)
                old_bytes = self.path.read_bytes()
                runtime = (await self.get_body())["keyword_reply_runtime"]
                self.assertEqual(runtime["version"], 1)
                self.assertIs(runtime["supported"], True)
                self.assertEqual(runtime["status"], expected)
                self.assertIs(runtime["enabled"], enabled is True)
                self.assertIs(runtime["applied"], applied)
                self.assertRegex(runtime["baseline"], r"^runtime-v1:[0-9a-f]{64}$")
                self.assertNotIn("PRIVATE_TEST_VALUE", json.dumps(runtime))
                self.assertEqual(self.path.read_bytes(), old_bytes)

    async def test_disabled_disk_online_enabled_reports_pending_then_save_closes_live(self):
        self.seed({"a": "reply"}, False)
        self.publish().keyword_replies_enabled = True
        runtime = (await self.get_body())["keyword_reply_runtime"]
        self.assertEqual(runtime["status"], "pending_reload")
        response = await self.client.put(self.url, json={"data": {}, "keyword_reply_activation": self.activation(False)})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(self.instance.config.keyword_replies_enabled, False)
        self.assertEqual((await self.get_body())["keyword_reply_runtime"]["status"], "disabled")

    async def test_activation_and_joint_save_return_fresh_editor_and_runtime_views(self):
        self.seed({"first": "reply", "second": "reply"}, False)
        before = await self.get_body()
        body = {"data": {"nickname": "active"}, "keyword_reply_activation": self.activation(True)}
        response = await self.client.put(self.url, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        latest = await self.get_body()
        self.assertEqual(saved["keyword_reply_runtime"], latest["keyword_reply_runtime"])
        self.assertEqual(saved["keyword_reply_editor"], latest["keyword_reply_editor"])
        self.assertEqual(saved["keyword_reply_runtime"]["status"], "active")
        self.assertNotEqual(saved["keyword_reply_runtime"]["baseline"], before["keyword_reply_runtime"]["baseline"])
        reordered = {"second": "new\n[CQ:at,qq=1]", "first": "reply"}
        response = await self.client.put(self.url, json={
            "data": {}, "keyword_reply_activation": self.activation(True), **self.editor_options(reordered),
        })
        self.assertEqual(response.status_code, 200, response.text)
        latest = await self.get_body()
        self.assertEqual(response.json()["keyword_reply_runtime"], latest["keyword_reply_runtime"])
        self.assertEqual(response.json()["keyword_reply_editor"], latest["keyword_reply_editor"])
        self.assertEqual(response.json()["keyword_reply_editor"]["entries"], _entries(reordered))
        self.assertEqual(list(self.raw()["keyword_replies"]), list(reordered))

    async def test_strict_activation_request_errors_are_400_without_any_write(self):
        self.seed({"a": "reply"}, False)
        old_bytes = self.path.read_bytes()
        for activation in _invalid_activations(self.activation(True)["baseline"]):
            with self.subTest(activation=activation):
                response = await self.client.put(self.url, json={"data": {"nickname": "no"}, "keyword_reply_activation": activation})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"]["field"], "keyword_reply_activation")
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, self.bot)

    async def test_data_switch_bypass_is_400_even_without_runtime_or_service(self):
        old_bytes = self.path.read_bytes()
        for supported in (True, False):
            if not supported:
                self.panel._keyword_runtime = None
                self.panel._persona_service = None
            for value in (True, False, None, "true", 1):
                with self.subTest(supported=supported, value=value):
                    response = await self.client.put(self.url, json={"data": {"keyword_replies_enabled": value, "nickname": "no"}})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(response.json()["detail"]["field"], "keyword_reply_activation")
                    self.assertEqual(self.path.read_bytes(), old_bytes)

    async def test_legacy_put_fallback_ignores_unknown_and_protected_fields(self):
        self.panel._persona_service = None
        self.seed({"a": "reply"}, "malformed", nickname="before")
        old = self.raw()
        response = await self.client.put(self.url, json={"data": {
            "nickname": "after",
            "__dict__": {"keyword_replies": {"injected": "value"}},
            "save": "not callable",
            "to_dict": "shadowed",
            "bot_id": "bot_999",
            "persona": "legacy injection",
        }})
        self.assertEqual(response.status_code, 200, response.text)
        updated = self.raw()
        self.assertEqual(updated["nickname"], "after")
        self.assertEqual(updated["keyword_replies"], old["keyword_replies"])
        self.assertEqual(updated["keyword_replies_enabled"], "malformed")
        self.assertEqual(updated["bot_id"], self.bot_id)
        self.assertEqual(updated["persona"], old["persona"])
        self.assertIsInstance(BotConfig.load(self.path), BotConfig)

        unchanged = self.path.read_bytes()
        response = await self.client.put(self.url, json={"data": {"keyword_replies_enabled": True}})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.path.read_bytes(), unchanged)

    async def test_absent_runtime_or_shared_service_disables_capability_and_returns_503(self):
        self.seed({"old": "reply"}, False)
        for missing in ("runtime", "service"):
            with self.subTest(missing=missing):
                self.panel._keyword_runtime = None if missing == "runtime" else self.runtime
                self.panel._persona_service = None if missing == "service" else self.service
                view = await self.get_body()
                self.assertIs(view["keyword_reply_runtime"]["supported"], False)
                self.assertEqual(view["keyword_reply_runtime"]["status"], "unavailable")
                self.assertIs(view["keyword_reply_runtime"]["applied"], False)
                self.assertIs(view["keyword_reply_editor"]["editable"], missing != "service")
                old_bytes = self.path.read_bytes()
                with patch.object(BotConfig, "save", side_effect=AssertionError("activation used fallback save")):
                    response = await self.client.put(self.url, json={"data": {"nickname": "no"}, "keyword_reply_activation": self.activation(True)})
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["detail"]["field"], "keyword_reply_activation")
                self.assertEqual(self.path.read_bytes(), old_bytes)
        self.panel._keyword_runtime = None
        self.panel._persona_service = self.service
        response = await self.client.put(self.url, json={"data": {}, **self.editor_options({"new": "v1"})})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.raw()["keyword_replies"], {"new": "v1"})
        self.assertIs(self.raw()["keyword_replies_enabled"], False)

    async def test_rule_content_order_switch_and_foreign_runtime_tokens_are_409(self):
        original = {"a": "first", "b": "second"}
        for rules, enabled in (
            ({"a": "competing", "b": "second"}, False),
            ({"b": "second", "a": "first"}, False),
            (original, True),
        ):
            with self.subTest(rules=rules, enabled=enabled):
                self.seed(original, False, nickname="before")
                body = {"data": {"nickname": "no"}, "keyword_reply_activation": self.activation(True)}
                self.seed(rules, enabled, nickname="competing")
                published = self.publish()
                old_bytes = self.path.read_bytes()
                response = await self.client.put(self.url, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["field"], "keyword_reply_activation")
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.assertIs(self.instance.config, published)
        token = keyword_runtime_baseline("bot_other", self.raw()["keyword_replies"], True)
        response = await self.client.put(self.url, json={"data": {}, "keyword_reply_activation": self.activation(False, token)})
        self.assertEqual(response.status_code, 409, response.text)

    async def test_both_editor_and_activation_baselines_are_required_to_match(self):
        self.seed({"old": "reply"}, False)
        old_editor = self.editor_options({"local": "draft"})
        old_activation = self.activation(True)
        self.seed({"competing": "reply"}, False)
        latest = self.path.read_bytes()
        for options, activation, field in (
            (old_editor, self.activation(True), "keyword_reply_baseline"),
            (self.editor_options({"local": "draft"}), old_activation, "keyword_reply_activation"),
        ):
            with self.subTest(field=field):
                response = await self.client.put(self.url, json={"data": {"nickname": "no"}, "keyword_reply_activation": activation, **options})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["field"], field)
                self.assertEqual(self.path.read_bytes(), latest)
                self.assertIs(self.instance.config, self.bot)

    async def test_api_conflict_is_checked_after_real_file_lock_wait(self):
        self.seed({"a": "old"}, False)
        body = {"data": {"nickname": "no"}, "keyword_reply_activation": self.activation(True)}
        reached = asyncio.Event()
        lock = _get_lock(str(self.path.absolute()))
        with self.observe_path_lock(reached, lock):
            async with lock:
                saving = asyncio.create_task(self.client.put(self.url, json=body))
                await asyncio.wait_for(reached.wait(), 2)
                self.assertFalse(saving.done())
                self.seed({"a": "competing"}, False, nickname="competing")
                competing = self.path.read_bytes()
            response = await asyncio.wait_for(saving, 2)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["field"], "keyword_reply_activation")
        self.assertEqual(self.path.read_bytes(), competing)
        self.assertIs(self.instance.config, self.bot)

    async def test_active_invalid_candidates_are_400_and_explicit_close_is_allowed(self):
        for rules in ({" ": "old"}, {"Foo": "one", "foo": "two"}, {"bad": 7}, None):
            with self.subTest(rules=rules):
                self.seed(rules, False, nickname="before")
                old_bytes = self.path.read_bytes()
                response = await self.client.put(self.url, json={"data": {"nickname": "no"}, "keyword_reply_activation": self.activation(True)})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"]["field"], "keyword_reply_entries")
                self.assertEqual(self.path.read_bytes(), old_bytes)
                self.seed(rules, True)
                response = await self.client.put(self.url, json={"data": {"nickname": "closed"}, "keyword_reply_activation": self.activation(False)})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(self.raw()["keyword_replies_enabled"], False)
                self.assertEqual(self.raw()["keyword_replies"], rules)
                self.assertEqual(self.raw()["nickname"], "closed")

    async def test_legacy_and_v1_omit_switch_preserve_enabled_and_validate_active_rules(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.seed({"old": "reply"}, enabled)
                initial = (await self.get_body())["keyword_reply_runtime"]["baseline"]
                response = await self.client.put(self.url, json={"data": {}, **self.editor_options({"v1": "reply"})})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(self.raw()["keyword_replies_enabled"], enabled)
                response = await self.client.put(self.url, json={"data": {"keyword_replies": {"legacy": "reply"}}})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(self.raw()["keyword_replies_enabled"], enabled)
                self.assertNotEqual((await self.get_body())["keyword_reply_runtime"]["baseline"], initial)
        old_bytes = self.path.read_bytes()
        published = self.instance.config
        response = await self.client.put(self.url, json={"data": {"keyword_replies": {" ": "invalid"}, "nickname": "no"}})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertIs(self.instance.config, published)

    async def test_rules_only_save_returns_raw_switch_baseline_for_enable_and_close(self):
        for stored in (_MISSING, False, True, "true", "false", 1, 0, None, [], {"old": [1]}):
            for enabled in (True, False):
                with self.subTest(stored=stored, enabled=enabled):
                    self.seed({"old": "reply"}, stored)
                    self.publish()
                    response = await self.client.put(self.url, json={
                        "data": {}, **self.editor_options({"new": "reply"}),
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    saved = response.json()["keyword_reply_runtime"]
                    latest = (await self.get_body())["keyword_reply_runtime"]
                    self.assertEqual(saved, latest)
                    expected = False if stored is _MISSING else stored
                    self.assertEqual(saved["baseline"], keyword_runtime_baseline(
                        self.bot_id, {"new": "reply"}, expected,
                    ))
                    self.assertEqual(saved["status"], "active" if stored is True else (
                        "disabled" if stored is _MISSING or type(stored) is bool else "invalid"
                    ))
                    if stored is _MISSING:
                        self.assertNotIn("keyword_replies_enabled", self.raw())
                    else:
                        self.assertEqual(self.raw()["keyword_replies_enabled"], stored)
                        self.assertIs(type(self.raw()["keyword_replies_enabled"]), type(stored))
                    saved_bytes = self.path.read_bytes()
                    with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
                        noop = await self.client.put(self.url, json={
                            "data": {}, **self.editor_options({"new": "reply"}),
                        })
                    self.assertEqual(noop.status_code, 200, noop.text)
                    self.assertEqual(noop.json()["keyword_reply_runtime"], saved)
                    self.assertEqual(self.path.read_bytes(), saved_bytes)
                    response = await self.client.put(self.url, json={
                        "data": {}, "keyword_reply_activation": {
                            "version": 1, "enabled": enabled, "baseline": saved["baseline"],
                        },
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    if stored is _MISSING and enabled is False:
                        self.assertNotIn("keyword_replies_enabled", self.raw())
                    else:
                        self.assertIs(self.raw()["keyword_replies_enabled"], enabled)
                    self.assertEqual(response.json()["keyword_reply_runtime"],
                                     (await self.get_body())["keyword_reply_runtime"])

    async def test_rules_only_response_preserves_raw_state_without_runtime_capability(self):
        self.panel._keyword_runtime = None
        self.seed({"old": "reply"}, "false")
        response = await self.client.put(self.url, json={
            "data": {}, **self.editor_options({"new": "reply"}),
        })
        self.assertEqual(response.status_code, 200, response.text)
        runtime = response.json()["keyword_reply_runtime"]
        self.assertIs(runtime["supported"], False)
        self.assertEqual(runtime, (await self.get_body())["keyword_reply_runtime"])
        self.assertEqual(runtime["baseline"], keyword_runtime_baseline(
            self.bot_id, {"new": "reply"}, "false",
        ))
        self.assertEqual(self.raw()["keyword_replies_enabled"], "false")

    async def test_save_response_uses_its_own_snapshot_if_another_transaction_follows(self):
        self.seed({"old": "reply"}, "false")
        options = self.editor_options({"submitted": "reply"})
        original_save = self.service.update_bot_config_with_snapshot

        async def save_then_compete(*args, **kwargs):
            saved = await original_save(*args, **kwargs)
            await original_save(
                self.bot_id, {"keyword_replies": {"competing": "reply"}},
                keyword_reply_activation=self.activation(True),
            )
            return saved

        with patch.object(self.service, "update_bot_config_with_snapshot", side_effect=save_then_compete):
            response = await self.client.put(self.url, json={"data": {}, **options})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["keyword_reply_editor"]["entries"], _entries({"submitted": "reply"}))
        returned = body["keyword_reply_runtime"]
        self.assertEqual(returned["baseline"], keyword_runtime_baseline(
            self.bot_id, {"submitted": "reply"}, "false",
        ))
        latest = (await self.get_body())["keyword_reply_runtime"]
        self.assertNotEqual(returned["baseline"], latest["baseline"])
        self.assertEqual(self.raw()["keyword_replies"], {"competing": "reply"})
        self.assertIs(self.raw()["keyword_replies_enabled"], True)
        stale = await self.client.put(self.url, json={
            "data": {}, "keyword_reply_activation": {
                "version": 1, "enabled": False, "baseline": returned["baseline"],
            },
        })
        self.assertEqual(stale.status_code, 409, stale.text)

    async def test_get_and_unrelated_save_keep_legacy_raw_switch_semantics(self):
        for enabled in (_MISSING, "true", "false", None, 1, 0):
            with self.subTest(enabled=enabled):
                self.seed({"old": "reply"}, enabled, nickname="before")
                self.publish()
                old_bytes = self.path.read_bytes()
                body = await self.get_body()
                self.assertIs(body["keyword_replies_enabled"], False)
                self.assertIs(body["keyword_reply_runtime"]["enabled"], False)
                self.assertEqual(body["keyword_reply_runtime"]["status"], "disabled" if enabled is _MISSING else "invalid")
                self.assertEqual(self.path.read_bytes(), old_bytes)
                response = await self.client.put(self.url, json={"data": {"nickname": "after"}})
                self.assertEqual(response.status_code, 200, response.text)
                if enabled is _MISSING:
                    self.assertNotIn("keyword_replies_enabled", self.raw())
                else:
                    self.assertEqual(self.raw()["keyword_replies_enabled"], enabled)
                    self.assertIs(type(self.raw()["keyword_replies_enabled"]), type(enabled))

    async def test_get_waits_for_partial_writer_and_returns_one_coherent_snapshot(self):
        raw = self.seed({"old": "reply"}, False)
        reached = asyncio.Event()
        lock = _get_lock(str(self.path.absolute()))
        path_key = str(self.path.absolute())
        with patch(
            "mohobot.file_store._get_lock",
            side_effect=lambda key: _ObservedLock(lock, reached) if key == path_key else _get_lock(key),
        ):
            async with lock:
                self.path.write_text('{"bot_id":', encoding="utf-8")
                reading = asyncio.create_task(self.client.get(self.url))
                try:
                    await asyncio.wait_for(reached.wait(), 2)
                    self.assertFalse(reading.done())
                finally:
                    raw.update(keyword_replies={"new": "reply"}, keyword_replies_enabled=True)
                    self.path.write_text(json.dumps(raw), encoding="utf-8")
                    complete = self.path.read_bytes()
            response = await asyncio.wait_for(reading, 2)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["keyword_replies"], {"new": "reply"})
        self.assertIs(body["keyword_reply_runtime"]["enabled"], True)
        self.assertEqual(
            body["keyword_reply_runtime"]["baseline"],
            keyword_runtime_baseline(self.bot_id, {"new": "reply"}, True),
        )
        self.assertEqual(body["keyword_reply_runtime"]["status"], "pending_reload")
        self.assertEqual(self.path.read_bytes(), complete)
        self.assertIs(self.instance.config, self.bot)

    async def test_config_read_503_is_safe_and_never_writes_or_publishes(self):
        for content in (
            b'{"nickname":"PRIVATE_TEST_VALUE",', b'\xff PRIVATE_TEST_VALUE',
            b'["PRIVATE_TEST_VALUE"]', b'{"persona": {"private":"PRIVATE_TEST_VALUE"}}',
            b'{"touch_replies": 123, "nickname":"PRIVATE_TEST_VALUE"}',
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                response = await self.client.get(self.url)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["detail"]["field"], "config")
                self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
                self.assertNotIn(str(self.path), response.text)
                self.assertNotIn("keyword_reply_runtime", response.json())
                self.assertEqual(self.path.read_bytes(), content)
                self.assertIs(self.instance.config, self.bot)
        self.path.write_text(json.dumps(self.bot.to_dict()), encoding="utf-8")
        with patch.object(BotConfig, "load", side_effect=PermissionError("PRIVATE_TEST_VALUE")):
            response = await self.client.get(self.url)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
        self.assertEqual((await self.get_body())["keyword_reply_runtime"]["status"], "disabled")

    async def test_atomic_api_write_failure_is_safe_and_retry_and_noop_work(self):
        self.seed({"a": "reply"}, False)
        old_bytes = self.path.read_bytes()
        body = {"data": {"nickname": "after"}, "keyword_reply_activation": self.activation(True)}
        with patch("mohobot.persona_service.os.replace", side_effect=OSError("PRIVATE_TEST_VALUE")):
            response = await self.client.put(self.url, json=body)
        self.assertEqual(response.status_code, 500, response.text)
        self.assertNotIn("PRIVATE_TEST_VALUE", response.text)
        self.assertNotIn(str(self.path), response.text)
        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertIs(self.instance.config, self.bot)
        response = await self.client.put(self.url, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        after = self.path.read_bytes()
        with patch("mohobot.persona_service._atomic_json", side_effect=AssertionError("no-op wrote")):
            response = await self.client.put(self.url, json={"data": {}, "keyword_reply_activation": self.activation(True)})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.path.read_bytes(), after)
        self.assertIs(self.instance.config.keyword_replies_enabled, True)

    async def test_identity_missing_and_persona_guards_remain_atomic(self):
        self.seed({"a": "old"}, False)
        other = self.bots.create_bot("other")
        other_path = self.bots._bot_config_path(other.bot_id)
        other_bytes = other_path.read_bytes()
        old_bytes = self.path.read_bytes()
        for data in ({"bot_id": other.bot_id, "nickname": "no"}, {"persona": "legacy"}, {"persona_id": "missing", "nickname": "no"}):
            response = await self.client.put(self.url, json={"data": data, "keyword_reply_activation": self.activation(True)})
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(self.path.read_bytes(), old_bytes)
        missing_url = "/api/bots/bot_missing/config"
        self.assertEqual((await self.client.get(missing_url)).status_code, 404)
        response = await self.client.put(missing_url, json={"data": {}, "keyword_reply_activation": self.activation(True)})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertFalse((self.root / "bots/bot_missing").exists())
        self.seed({"a": "old"}, False, bot_id=other.bot_id)
        wrong_identity = self.path.read_bytes()
        self.assertEqual((await self.client.get(self.url)).status_code, 400)
        response = await self.client.put(self.url, json={"data": {}, "keyword_reply_activation": self.activation(True)})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.path.read_bytes(), wrong_identity)
        self.assertEqual(other_path.read_bytes(), other_bytes)
        self.assertIs(self.instance.config, self.bot)


def _run_keyword_runtime_suite():
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(case)
        for case in (KeywordRuntimeHelperTests, KeywordRuntimeServiceTests, KeywordRuntimeAPITests)
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise AssertionError(f"Keyword runtime suite failed: {len(result.failures)} failures, {len(result.errors)} errors")


def test_keyword_runtime_suite():
    """Expose every case to the legacy runner, even if pytest was imported."""
    _run_keyword_runtime_suite()


# Pytest already collects the unittest classes; the legacy runner ignores this
# discovery flag and still invokes the module-level compatibility entry.
test_keyword_runtime_suite.__test__ = False


if __name__ == "__main__":
    _run_keyword_runtime_suite()
