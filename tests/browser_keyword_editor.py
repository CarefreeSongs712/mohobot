"""Opt-in real Firefox acceptance for the keyword editor (POSIX, no live backend).

Run from any directory: python tests/browser_keyword_editor.py --firefox /path/to/firefox
Only the repository panel HTML is served, on an ephemeral loopback port. The
checks replace api with in-memory responses; apiJSON/personaReadJSON stay real.
Output goes to a fresh temporary directory, or a new --output directory.
"""

import argparse
import asyncio
import base64
import hashlib
import http.server
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
from urllib.parse import urlsplit

from websockets.asyncio.client import connect

from _keyword_browser_checks import (
    acceptance,
    extra_acceptance,
    focus_acceptance,
    runtime_acceptance,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "mohobot/web_panel/static/index.html"
EXPECTED_PROBES = 50


class BiDi:
    """Small sequential WebDriver BiDi client; input uses native browser actions."""

    def __init__(self, ws, out, report):
        self.ws = ws
        self.out = out
        self.report = report
        self.sequence = 0
        self.events = []
        self.context = None

    async def call(self, method, params):
        self.sequence += 1
        await self.ws.send(
            json.dumps({"id": self.sequence, "method": method, "params": params})
        )
        async with asyncio.timeout(30):
            while True:
                reply = json.loads(await self.ws.recv())
                if reply.get("id") == self.sequence:
                    if reply.get("type") == "error":
                        raise RuntimeError(json.dumps(reply, ensure_ascii=False))
                    return reply.get("result", {})
                self.events.append(reply)

    async def ev(self, expression):
        result = await self.call(
            "script.evaluate",
            {
                "expression": "(async()=>JSON.stringify(await (0,eval)("
                + json.dumps(expression)
                + ")))()",
                "target": {"context": self.context},
                "awaitPromise": True,
                "resultOwnership": "none",
                "userActivation": True,
            },
        )
        if result.get("type") == "exception":
            raise RuntimeError(json.dumps(result, ensure_ascii=False))
        value = result.get("result", {}).get("value")
        return json.loads(value) if value is not None else None

    async def click(self, selector, *, allow_disabled=False):
        position = await self.ev(
            """(()=>{
            const e=document.querySelector("""
            + json.dumps(selector)
            + """);
            if(!e) throw new Error('Missing click target');
            e.scrollIntoView({block:'center',inline:'nearest'});
            const r=e.getBoundingClientRect();
            return {x:r.x+r.width/2,y:r.y+r.height/2,disabled:e.disabled};
        })()"""
        )
        if position.get("disabled") and not allow_disabled:
            raise AssertionError("Disabled click target: " + selector)
        await self.call(
            "input.performActions",
            {
                "context": self.context,
                "actions": [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {
                                "type": "pointerMove",
                                "x": round(position["x"]),
                                "y": round(position["y"]),
                                "origin": "viewport",
                                "duration": 0,
                            },
                            {"type": "pointerDown", "button": 0},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            },
        )

    async def keys(self, text=None, special=None, select_all=False):
        actions = []
        if select_all:
            actions.extend(
                [
                    {"type": kind, "value": key}
                    for kind, key in (
                        ("keyDown", "\ue009"),
                        ("keyDown", "a"),
                        ("keyUp", "a"),
                        ("keyUp", "\ue009"),
                    )
                ]
            )
        for key in [
            *("\ue007" if char == "\n" else char for char in text or ""),
            *(special or []),
        ]:
            actions.extend(
                [{"type": "keyDown", "value": key}, {"type": "keyUp", "value": key}]
            )
        await self.call(
            "input.performActions",
            {
                "context": self.context,
                "actions": [
                    {
                        "type": "key",
                        "id": "keyboard",
                        "actions": actions,
                    }
                ],
            },
        )

    async def fill(self, selector, text):
        await self.click(selector)
        await self.keys(text, select_all=True)

    async def screenshot(self, name):
        result = await self.call(
            "browsingContext.captureScreenshot",
            {
                "context": self.context,
                "origin": "viewport",
                "format": {"type": "image/png"},
            },
        )
        path = self.out / name
        path.write_bytes(base64.b64decode(result["data"]))
        return str(path)

    async def state(self):
        return await self.ev("""({
            bot:keywordEditorState?.botId,entries:keywordEditorState?.entries,
            originalEntries:keywordEditorState?.originalEntries,baseline:keywordEditorState?.baseline,
            pending:!!keywordEditorState?.pending,saving:keywordEditorState?.saving,
            runtimeEnabled:keywordEditorState?.runtimeEnabled,
            runtimeSupported:keywordEditorState?.runtimeSupported,
            changed:botDraftChanged(keywordEditorState),
            message:document.getElementById('config-bot-status').textContent,
            focus:document.activeElement?.id,puts:fake.calls.filter(c=>c.method==='PUT'),calls:fake.calls
        })""")

    def probe(self, name, passed, details):
        self.report["probes"].append(
            {"name": name, "passed": bool(passed), "details": details}
        )
        print(("PASS " if passed else "FAIL ") + name, flush=True)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def port_closed(port):
    if port is None:
        return False
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def group_exists(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def run(firefox, out):
    html = SOURCE.read_bytes()
    inputs = (SOURCE, Path(__file__), ROOT / "tests/_keyword_browser_checks.py")
    before = {str(path.relative_to(ROOT)): digest(path) for path in inputs}
    report = {
        "probes": [],
        "http_requests": [],
        "browser": firefox,
        "source_sha256_exercised": hashlib.sha256(html).hexdigest(),
        "tested_sources_sha256": before,
        "expected_total": EXPECTED_PROBES,
        "scope": "Actual panel HTML and API wrappers; in-memory API; POSIX Firefox only; no live backend",
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            report["http_requests"].append({"method": "GET", "path": self.path})
            self.send_response(200 if self.path in ("/", "/index.html") else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if self.path in ("/", "/index.html"):
                self.wfile.write(html)

        def do_POST(self):
            report["http_requests"].append({"method": self.command, "path": self.path})
            self.send_response(405)
            self.end_headers()

        do_PUT = do_POST

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    report["url"] = f"http://127.0.0.1:{server.server_port}/"
    process = None
    bidi_port = None
    bidi = None
    try:
        directories = {
            name: out / name
            for name in ("profile", "home", "runtime", "config", "cache", "data")
        }
        for directory in directories.values():
            directory.mkdir(mode=0o700)
        preferences = {
            "browser.shell.checkDefaultBrowser": False,
            "browser.aboutwelcome.enabled": False,
            "browser.startup.homepage": "about:blank",
            "browser.newtabpage.enabled": False,
            "datareporting.policy.dataSubmissionEnabled": False,
            "toolkit.telemetry.enabled": False,
            "toolkit.telemetry.unified": False,
            "toolkit.telemetry.server": "",
            "app.update.enabled": False,
            "app.normandy.enabled": False,
            "app.shield.optoutstudies.enabled": False,
            "network.captive-portal-service.enabled": False,
            "network.connectivity-service.enabled": False,
            "browser.safebrowsing.downloads.enabled": False,
            "browser.safebrowsing.malware.enabled": False,
            "browser.safebrowsing.phishing.enabled": False,
            "browser.search.update": False,
            "extensions.update.enabled": False,
            "extensions.getAddons.cache.enabled": False,
            "network.prefetch-next": False,
            "network.dns.disablePrefetch": True,
            "network.http.speculative-parallel-limit": 0,
            "network.proxy.type": 0,
        }
        (directories["profile"] / "user.js").write_text(
            "".join(
                f"user_pref({json.dumps(key)}, {json.dumps(value)});\n"
                for key, value in preferences.items()
            ),
            encoding="utf-8",
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.lower().endswith("_proxy")
        }
        env.update(
            {
                "HOME": str(directories["home"]),
                "XDG_RUNTIME_DIR": str(directories["runtime"]),
                "XDG_CONFIG_HOME": str(directories["config"]),
                "XDG_CACHE_HOME": str(directories["cache"]),
                "XDG_DATA_HOME": str(directories["data"]),
                "MOZ_HEADLESS": "1",
                "MOZ_CRASHREPORTER_DISABLE": "1",
            }
        )
        version = subprocess.run(
            [firefox, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        report["browser_version"] = version.stdout.strip()
        command = [
            firefox,
            "--headless",
            "--no-remote",
            "--profile",
            str(directories["profile"]),
            "--remote-debugging-port=0",
            "about:blank",
        ]
        log = out / "firefox.log"
        with log.open("w", encoding="utf-8") as handle:
            process = subprocess.Popen(
                command,
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            report["firefox_pid"] = process.pid
        async with asyncio.timeout(150):
            endpoint = None
            for _ in range(150):
                found = re.search(
                    r"WebDriver BiDi listening on (ws://[^\s]+)",
                    log.read_text(encoding="utf-8"),
                )
                if found:
                    endpoint = found.group(1)
                    break
                if process.poll() is not None:
                    raise RuntimeError(
                        f"Firefox exited {process.returncode}; see firefox.log"
                    )
                await asyncio.sleep(0.1)
            if not endpoint:
                raise RuntimeError(
                    "Firefox did not provide a WebDriver BiDi endpoint; see firefox.log"
                )
            bidi_port = urlsplit(endpoint).port
            options = {"max_size": 30_000_000}
            if "proxy" in inspect.signature(connect).parameters:
                options["proxy"] = None
            async with connect(endpoint.rstrip("/") + "/session", **options) as ws:
                bidi = BiDi(ws, out, report)
                await acceptance(bidi, report)
                await extra_acceptance(bidi, report)
                await runtime_acceptance(bidi, report)
                await focus_acceptance(bidi, report)
    except Exception:
        report["harness_error"] = traceback.format_exc()
        print(report["harness_error"], file=sys.stderr, flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        if process is not None:
            if group_exists(process.pid):
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
            await asyncio.sleep(0.2)
        report["cleanup"] = {
            "http_closed": port_closed(server.server_port),
            "http_thread_stopped": not thread.is_alive(),
            "bidi_closed": port_closed(bidi_port),
            "firefox_reaped": process is not None and process.poll() is not None,
            "firefox_group_reaped": process is not None
            and not group_exists(process.pid),
        }
        report["console_events"] = bidi.events if bidi else []
        report["source_stable"] = (
            before[str(SOURCE.relative_to(ROOT))] == report["source_sha256_exercised"]
            and all(digest(ROOT / path) == value for path, value in before.items())
        )
        report["passed"] = sum(probe["passed"] for probe in report["probes"])
        report["total"] = len(report["probes"])
        names = [probe["name"] for probe in report["probes"]]
        success = (
            report["passed"] == report["total"] == EXPECTED_PROBES
            and len(set(names)) == len(names)
            and not report.get("harness_error")
            and report["source_stable"]
            and all(report["cleanup"].values())
        )
        report["exitcode"] = 0 if success else 1
        (out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    key: report.get(key)
                    for key in (
                        "passed",
                        "total",
                        "source_stable",
                        "cleanup",
                        "exitcode",
                    )
                }
            ),
            flush=True,
        )
        print(f"Report: {out / 'report.json'}", flush=True)
    return report["exitcode"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--firefox", default=os.environ.get("FIREFOX_BINARY") or shutil.which("firefox")
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="New directory for JSON, screenshots and temporary browser profile",
    )
    args = parser.parse_args()
    if os.name != "posix":
        parser.error("This opt-in harness currently supports POSIX Firefox only")
    if not args.firefox or not Path(args.firefox).is_file():
        parser.error("Firefox is required; specify the native binary with --firefox")
    firefox = str(Path(args.firefox).resolve())
    out = (
        args.output.resolve()
        if args.output
        else Path(tempfile.mkdtemp(prefix="mohobot-keyword-browser-"))
    )
    if args.output:
        out.mkdir(parents=True, exist_ok=False)
    return asyncio.run(run(firefox, out))


if __name__ == "__main__":
    raise SystemExit(main())
