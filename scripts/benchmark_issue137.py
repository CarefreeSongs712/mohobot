#!/usr/bin/env python3
"""Offline issue #137 benchmark: fixed Git engine versus the current SQLite engine.

Run from the repository with its virtualenv, for example::

    .venv/bin/python -B scripts/benchmark_issue137.py \
        --sessions 1000,5000,10000 --waves 10 --warmup 2

Only synthetic state inside TemporaryDirectory is written. No bot startup, user
configuration, network, production data, Git mutation, or absolute timing limit
is involved. Stdout is one JSON document; --progress uses stderr outside samples.
The historical engine source is loaded unchanged from BASELINE through git show
and importlib as a temporary proactive_chat_core submodule. Its dependencies are
from this checkout, so this compares engine persistence paths, not two releases.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import importlib.util
import json
import math
import os
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Do not leave import caches in the checkout when this standalone probe runs.
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "plugins/proactive_chat/proactive_chat_core"
BASELINE = "555db55c4e2776e55e08feb3808a0d7c05d04c39"
ENGINE_PATH = "plugins/proactive_chat/proactive_chat_core/engine.py"
CONCURRENCY = 8
NOW = 1_800_000_000.0
IO_FIELDS = ("rchar", "wchar", "read_bytes", "write_bytes")


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=ROOT, check=True,
        capture_output=True, text=True, encoding="utf-8",
    ).stdout


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return digest(path), stat.st_size, stat.st_mtime_ns


def process_io() -> dict[str, int] | None:
    try:
        text = Path("/proc/self/io").read_text(encoding="ascii")
    except OSError:
        return None
    values = dict(line.split(":", 1) for line in text.splitlines())
    return {field: int(values[field]) for field in IO_FIELDS}


def summary(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "median_ms": statistics.median(ordered) if ordered else None,
        "p95_ms": ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)] if ordered else None,
        "max_ms": ordered[-1] if ordered else None,
    }


def identities(count: int) -> list[tuple[str, str]]:
    # Two lanes share each bot; every wave spans four independent bots.
    return [(f"fake-bot-{index % 4}", str(100_000 + index)) for index in range(count)]


def seed(path: Path, pairs: list[tuple[str, str]]) -> dict[str, dict]:
    entries = {
        f"{bot}:{user}": {
            "last_message_time": NOW - 3600,
            "unanswered_count": 3,
            "sender_name": f"fake-user-{index:06d}",
            "last_scheduled_at": NOW - 3600,
            "next_trigger_time": NOW + 86_400,
            "auto_trigger_at": NOW + 172_800,
            "benchmark_marker": f"untouched-{index:06d}",
        }
        for index, (bot, user) in enumerate(pairs)
    }
    path.write_text(json.dumps({"version": 1, "sessions": entries}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return entries


def load_engines(directory: Path):
    sys.path[:0] = [str(ROOT), str(CORE.parent)]
    current = importlib.import_module("proactive_chat_core.engine")
    source = git("show", f"{BASELINE}:{ENGINE_PATH}")
    path = directory / "baseline_engine.py"
    path.write_text(source, encoding="utf-8")
    name = "proactive_chat_core._issue137_baseline"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot create historical engine import specification")
    baseline = importlib.util.module_from_spec(spec)
    sys.modules[name] = baseline
    try:
        spec.loader.exec_module(baseline)
    finally:
        sys.modules.pop(name, None)
    if not hasattr(current.ProactiveEngine, "_mutate_session"):
        raise RuntimeError("Current engine does not yet expose the incremental session API")
    return baseline, current, hashlib.sha256(source.encode("utf-8")).hexdigest()


class JsonEvidence:
    """Module-local JSON delegate, installed only in the untimed structural probe."""

    def __init__(self):
        self.counts = Counter()
        self.lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(json, name)

    def record(self, operation: str, value, text) -> None:
        sessions = value.get("sessions") if isinstance(value, dict) else None
        number = len(sessions) if isinstance(sessions, dict) else 1
        size = len(text.encode("utf-8")) if isinstance(text, str) else len(text)
        with self.lock:
            self.counts[f"{operation}_calls"] += 1
            self.counts[f"{operation}_session_objects"] += number
            self.counts[f"{operation}_utf8_bytes"] += size
            self.counts[f"{operation}_max_sessions_per_call"] = max(
                self.counts[f"{operation}_max_sessions_per_call"], number,
            )

    def loads(self, text, *args, **kwargs):
        result = json.loads(text, *args, **kwargs)
        self.record("decode", result, text)
        return result

    def dumps(self, value, *args, **kwargs):
        result = json.dumps(value, *args, **kwargs)
        self.record("encode", value, result)
        return result


class SqlEvidence:
    def __init__(self):
        self.counts = Counter()
        self.lock = threading.Lock()
        self.unbounded: list[str] = []

    def add(self, name: str, value: int = 1) -> None:
        with self.lock:
            self.counts[name] += value

    def trace(self, sql: str) -> None:
        normalized = " ".join(sql.upper().split())
        self.add("statements")
        self.add(f"verb_{normalized.split()[0].lower()}")
        if " FROM SESSIONS" in normalized:
            self.add("session_select_statements")
            if not (re.search(r"\bWHERE\s+BOT_ID\s*=", normalized)
                    and re.search(r"\bUSER_ID\s*=", normalized)):
                with self.lock:
                    self.unbounded.append(normalized[:160])
        if normalized.startswith(("INSERT INTO SESSIONS", "UPDATE SESSIONS", "DELETE FROM SESSIONS")):
            self.add("session_write_statements")

    def connection(self, connect):
        conn = connect()
        conn.set_trace_callback(self.trace)
        evidence = self

        class ObservedConnection:
            def __getattr__(self, name):
                return getattr(conn, name)

            def execute(self, statement, *args, **kwargs):
                before = conn.total_changes
                result = conn.execute(statement, *args, **kwargs)
                normalized = " ".join(statement.upper().split())
                if normalized.startswith(("INSERT INTO SESSIONS", "UPDATE SESSIONS", "DELETE FROM SESSIONS")):
                    evidence.add("session_rows_changed", conn.total_changes - before)
                return result

            def close(self):
                evidence.add("total_changes_including_metadata", conn.total_changes)
                conn.close()

        self.add("connections")
        return ObservedConnection()


async def wave(engine, targets, number: int) -> list[float]:
    async def update(lane, bot, user):
        start = time.perf_counter()
        await engine.on_private_message(bot, user, f"update-{number:06d}-{lane:02d}")
        return (time.perf_counter() - start) * 1000

    return await asyncio.gather(*(update(lane, bot, user)
                                  for lane, (bot, user) in enumerate(targets)))


async def measure(engine, targets, clock, waves: int, heartbeat_ms: float) -> dict:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    ready = asyncio.Event()
    delays: list[float] = []
    interval = heartbeat_ms / 1000

    async def heartbeat():
        deadline = loop.time() + interval
        ready.set()
        while not stop.is_set():
            await asyncio.sleep(max(0, deadline - loop.time()))
            now = loop.time()
            if not stop.is_set():
                delays.append(max(0, now - deadline) * 1000)
            # Re-arm from actual wake time, without catch-up samples for missed ticks.
            deadline = now + interval

    task = asyncio.create_task(heartbeat(), name="issue137-benchmark-heartbeat")
    await ready.wait()
    before = process_io()
    start = time.perf_counter()
    latencies: list[float] = []
    try:
        for number in range(waves):
            clock.value = NOW + number
            latencies.extend(await wave(engine, targets, number))
        elapsed = time.perf_counter() - start
        after = process_io()
    finally:
        stop.set()
        await task
    delta = None if before is None or after is None else {
        field: after[field] - before[field] for field in IO_FIELDS
    }
    return {
        "update_latency": summary(latencies),
        "heartbeat_delay": summary(delays),
        "elapsed_seconds": elapsed,
        "updates_per_second": len(latencies) / elapsed,
        "process_io_delta_bytes": delta,
        "process_io_bytes_per_update": None if delta is None else {
            key: value / len(latencies) for key, value in delta.items()
        },
    }


async def probe(engine, module, targets, current: bool) -> dict:
    """One extra, untimed eight-way wave: count payloads and actual SQL work."""
    codec = JsonEvidence()
    sql = SqlEvidence()
    with ExitStack() as stack:
        if current:
            store = engine._store
            storage_module = importlib.import_module(type(store).__module__)
            stack.enter_context(patch.object(storage_module, "json", codec))
            connect = store._connect
            stack.enter_context(patch.object(store, "_connect", lambda: sql.connection(connect)))
            snapshot = store._snapshot

            def observed_snapshot(row):
                if row is not None:
                    sql.add("session_payload_rows_decoded")
                return snapshot(row)

            async def forbid_global(*args, **kwargs):
                raise AssertionError("Ordinary update attempted a global state operation")

            stack.enter_context(patch.object(store, "_snapshot", observed_snapshot))
            stack.enter_context(patch.object(store, "read_all", forbid_global))
            stack.enter_context(patch.object(store, "mutate_all", forbid_global))
        else:
            file_store = importlib.import_module("mohobot.file_store")
            stack.enter_context(patch.object(file_store, "json", codec))
            update = module.json_update

            async def observed_update(*args, **kwargs):
                sql.add("legacy_global_json_update_calls")
                return await update(*args, **kwargs)

            stack.enter_context(patch.object(module, "json_update", observed_update))
        await wave(engine, targets, 999_999)
    if current:
        assert not sql.unbounded, f"Non-target session SQL: {sql.unbounded}"
        for field in ("session_select_statements", "session_write_statements",
                      "session_payload_rows_decoded", "session_rows_changed"):
            assert sql.counts[field] == CONCURRENCY, (field, sql.counts)
        for operation in ("decode", "encode"):
            assert codec.counts[f"{operation}_calls"] == CONCURRENCY, codec.counts
            assert codec.counts[f"{operation}_max_sessions_per_call"] == 1, codec.counts
    return {
        "updates": CONCURRENCY, "json": dict(codec.counts), "sql": dict(sql.counts),
        "sql_per_update": {key: value / CONCURRENCY for key, value in sql.counts.items()},
        "json_per_update": {key: value / CONCURRENCY for key, value in codec.counts.items()
                            if "_max_" not in key},
        "target_only_assertions_passed": True if current else None,
    }


async def verify(engine, expected, targets, number: int, clock) -> None:
    sessions = await engine._read_sessions()  # Deliberately outside all measurements.
    assert set(sessions) == set(expected), "Session loss or unexpected extra session"
    lanes = {f"{bot}:{user}": lane for lane, (bot, user) in enumerate(targets)}
    for key, entry in sessions.items():
        actual = {name: value for name, value in entry.items() if name != "_revision"}
        wanted = dict(expected[key])
        if key in lanes:
            wanted.update(last_message_time=clock.value, unanswered_count=0,
                          sender_name=f"update-{number:06d}-{lanes[key]:02d}",
                          last_scheduled_at=clock.value, next_trigger_time=clock.value + 1800)
            wanted.pop("auto_trigger_at", None)
        assert actual == wanted, f"Unexpected session state for {key}"


def database_details(path: Path) -> dict:
    with closing(sqlite3.connect(str(path))) as conn:
        settings = {name: conn.execute(f"PRAGMA {name}").fetchone()[0]
                    for name in ("journal_mode", "synchronous", "page_size", "wal_autocheckpoint")}
        plans = {}
        for column, order in (("next_trigger_time", "next_trigger_time, bot_id, user_id"),
                              ("auto_trigger_at", "bot_id, user_id")):
            plans[column] = [row[3] for row in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT bot_id, user_id FROM sessions "
                f"WHERE {column} IS NOT NULL AND {column}<=? ORDER BY {order}", (NOW,),
            )]
            assert any("INDEX" in detail.upper() for detail in plans[column]), plans
    return {"settings_on_separate_diagnostic_connection": settings, "due_query_plans": plans,
            "connection_policy": "Implementation opens/closes each operation; no benchmark keeper connection"}


async def case(module, current: bool, count: int, args, directory: Path) -> dict:
    label = "current" if current else "baseline"
    path = directory / f"{label}-{count}" / "state.json"
    path.parent.mkdir()
    pairs = identities(count)
    expected = seed(path, pairs)
    initial = fingerprint(path)
    clock = SimpleNamespace(value=NOW)

    def fake_ref(name):
        raise AssertionError(f"Message-observation benchmark must not request real service: {name}")

    engine = module.ProactiveEngine(
        state_path=path, get_ref=fake_ref, clock=lambda: clock.value,
        config={"min_interval_minutes": 30, "max_interval_minutes": 30,
                "enable_auto_trigger": False, "quiet_hours": ""},
    )
    targets = pairs[:CONCURRENCY]
    try:
        await engine.on_startup()  # Includes one-time SQLite import and startup maintenance.
        if current:
            assert fingerprint(path) == initial, "Migration rewrote the legacy JSON"
        for number in range(args.warmup):
            clock.value = NOW - args.warmup + number
            await wave(engine, targets, number)
        if args.progress:
            print(f"{label}: sessions={count}, measured updates={args.waves * CONCURRENCY}",
                  file=sys.stderr, flush=True)
        result = await measure(engine, targets, clock, args.waves, args.heartbeat_ms)
        await verify(engine, expected, targets, args.waves - 1, clock)
        if current:
            assert fingerprint(path) == initial, "Normal updates rewrote the legacy JSON"
        result["structural_probe"] = await probe(engine, module, targets, current)
        await verify(engine, expected, targets, 999_999, clock)
        if current:
            assert fingerprint(path) == initial, "Structural probe rewrote the legacy JSON"
            result["sqlite"] = database_details(engine._store.path)
        result.update(implementation=label, sessions=count, correctness_passed=True,
                      legacy_json_unchanged=fingerprint(path) == initial)
        return result
    finally:
        close = getattr(engine, "close", None)
        if close is not None:
            await close()


async def run(args) -> dict:
    environment = {
        "python": sys.version, "executable": sys.executable,
        "sqlite": sqlite3.sqlite_version, "platform": platform.platform(),
        "machine": platform.machine(), "logical_cpus": os.cpu_count(),
        "head": git("rev-parse", "HEAD").strip(),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=normal")),
        "source_sha256": {str(path.relative_to(ROOT)): digest(path) for path in (
            CORE / "engine.py", CORE / "state_store.py", CORE / "schedule.py",
            ROOT / "mohobot/file_store.py",
        )},
    }
    with tempfile.TemporaryDirectory(prefix="mohobot-issue137-") as temporary:
        directory = Path(temporary)
        baseline, current, baseline_hash = load_engines(directory)
        environment["temporary_filesystem_device"] = directory.stat().st_dev
        results = []
        for count in args.sessions:
            for module, is_current in ((baseline, False), (current, True)):
                results.append(await case(module, is_current, count, args, directory))
    final_hashes = {name: digest(ROOT / name) for name in environment["source_sha256"]}
    environment["source_changed_during_run"] = final_hashes != environment["source_sha256"]
    if environment["source_changed_during_run"]:
        environment["source_sha256_after_run"] = final_hashes
    return {
        "benchmark": "issue137-proactive-private-message", "environment": environment,
        "baseline": {"commit": BASELINE, "engine_sha256": baseline_hash,
                     "dependency_scope": "Only engine source is historical; dependencies use current checkout"},
        "parameters": {"sessions": args.sessions, "concurrency": CONCURRENCY,
                       "warmup_waves_per_case": args.warmup, "measured_waves_per_case": args.waves,
                       "updates_per_case": args.waves * CONCURRENCY,
                       "heartbeat_interval_ms": args.heartbeat_ms,
                       "structural_probe_updates_per_case": CONCURRENCY,
                       "case_order": "Ascending requested scales, baseline then current"},
        "measurement_notes": [
            "Latency measures each awaited on_private_message, including lock/worker waits, in waves of eight; p95 uses nearest rank.",
            "Heartbeat reports nonnegative lateness beyond the requested sleep interval; no catch-up ticks; hardware/load dependent.",
            "Seeding, startup/import, warmups, correctness reads, structural tracing, diagnostic connections, shutdown and cleanup are outside timed/I/O samples.",
            "Linux /proc/self/io deltas cover this process including worker threads during measured waves; snapshots themselves add small read accounting; no subprocess runs within this boundary.",
            "rchar/wchar are syscall-accounted bytes, including cache hits and any process output; read_bytes/write_bytes are kernel-accounted storage I/O, affected by page cache, filesystem and deferred writeback; these are not production or physical-device metrics.",
            "No benchmark fsync or checkpoint is forced; implementation commits, opens/closes and resulting implicit checkpoints within updates are included. SQLite durability settings differ from legacy JSON.",
            "SQL/JSON evidence comes from a separate extra eight-update wave; payload rows decoded and SQL total_changes are logical work, not physical page reads or rows visited by the SQLite VM.",
            "Only the first eight seeded sessions are repeatedly updated, spanning four bots and two users each; all other seeded sessions are verified unchanged.",
            "No network/configuration/bot assembly is used. This measures message observation persistence, not LLM generation, delivery or production throughput.",
        ],
        "results": results,
    }


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sessions", default="1000,5000,10000", help="Comma-separated session counts (each >=8)")
    parser.add_argument("--waves", type=int, default=10, help="Measured waves of eight updates (default: 10)")
    parser.add_argument("--warmup", type=int, default=2, help="Unmeasured warmup waves (default: 2)")
    parser.add_argument("--heartbeat-ms", type=float, default=1.0, help="Heartbeat sleep interval (default: 1 ms)")
    parser.add_argument("--progress", action="store_true", help="Print progress to stderr outside measurements")
    args = parser.parse_args()
    try:
        args.sessions = sorted(set(int(value) for value in args.sessions.split(",")))
    except ValueError:
        parser.error("--sessions must be comma-separated integers")
    if not args.sessions or min(args.sessions) < CONCURRENCY:
        parser.error("Each --sessions count must be at least 8")
    if args.waves < 1 or args.warmup < 0:
        parser.error("--waves must be positive and --warmup must be nonnegative")
    if not math.isfinite(args.heartbeat_ms) or args.heartbeat_ms <= 0:
        parser.error("--heartbeat-ms must be finite and positive")
    return args


if __name__ == "__main__":
    if sys.flags.optimize:
        raise SystemExit("Run without -O: benchmark correctness assertions must stay enabled")
    print(json.dumps(asyncio.run(run(parse_args())), ensure_ascii=False, indent=2, allow_nan=False))
