"""Unified workbench integration checks.

Covers the combinations the unit suites do not: the real Grab lifespan running
against a temporary data directory, the single-instance SQLite lock, state
persistence and shutdown, and SSH endpoints served by the same FastAPI app.
No network, SSH, browser or real user data is touched.
"""
import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import check_deps  # noqa: E402
import grab.app as grab_app  # noqa: E402
import hub  # noqa: E402
from sshmgr import config as ssh_config  # noqa: E402

PATHS = ("APP_ROOT", "CONFIG_DIR", "LOG_DIR", "TUNNEL_DIR", "INSTANCES_FILE",
         "SSH_CONFIG", "KNOWN_HOSTS", "KEY_PATH", "PUB_KEY_PATH")
LOOP = asyncio.new_event_loop()


def asgi(method, path, body=None, headers=None, query=""):
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    raw = [(b"host", b"127.0.0.1:8765"), (b"content-type", b"application/json"),
           (b"content-length", str(len(payload)).encode("ascii"))]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode("latin-1"), str(value).encode("latin-1")))
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode("utf-8"),
             "query_string": query.encode("utf-8"), "root_path": "",
             "headers": raw, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765)}
    sent, state, finished = [], {"body": False}, asyncio.Event()

    async def receive():
        if not state["body"]:
            state["body"] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            finished.set()

    LOOP.run_until_complete(hub.app(scope, receive, send))
    start = next(item for item in sent if item["type"] == "http.response.start")
    response_headers = {key.decode("latin-1").casefold(): value.decode("latin-1")
                        for key, value in start["headers"]}
    data = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
    parsed = json.loads(data) if data and "json" in response_headers.get("content-type", "") else None
    return start["status"], response_headers, parsed


PANEL = {"x-grab-panel": "1"}


class SingleApplicationTests(unittest.TestCase):
    def test_one_fastapi_instance_with_one_lifespan(self):
        self.assertIs(hub.app, grab_app.app)
        self.assertIsNotNone(hub.app.router.lifespan_context)

    def test_key_routes_exist_exactly_once(self):
        paths = [getattr(route, "path", None) for route in hub.app.routes]
        for path in ("/", "/ssh", "/api/task", "/api/start"):
            self.assertEqual(paths.count(path), 1, path)
        schema = hub.app.openapi()["paths"]
        for path in ("/api/task", "/api/start", "/api/ssh/meta", "/api/ssh/instances",
                     "/api/ssh/jobs/init", "/bridge/connect", "/bridge/next", "/bridge/reply"):
            self.assertIn(path, schema)
        signatures = [(getattr(route, "path", None), tuple(sorted(getattr(route, "methods", ()) or ())))
                      for route in hub.app.routes if getattr(route, "path", None)]
        self.assertEqual(len(signatures), len(set(signatures)))

    def test_engine_and_market_are_created_only_by_lifespan(self):
        self.assertFalse(hasattr(hub.app.state, "engine"))
        self.assertFalse(hasattr(hub.app.state, "market"))


class LifespanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "grab"
        self.saved = {name: getattr(ssh_config, name) for name in PATHS}
        base = Path(self.temp.name)
        ssh_config.APP_ROOT = base / "AutoDLManager"
        ssh_config.CONFIG_DIR = ssh_config.APP_ROOT / "config"
        ssh_config.LOG_DIR = base / "logs"
        ssh_config.TUNNEL_DIR = ssh_config.APP_ROOT / "tunnels"
        ssh_config.INSTANCES_FILE = ssh_config.CONFIG_DIR / "instances.json"
        ssh_config.SSH_CONFIG = base / ".ssh" / "config"
        ssh_config.KNOWN_HOSTS = base / ".ssh" / "known_hosts"
        ssh_config.KEY_PATH = base / ".ssh" / "key"
        ssh_config.PUB_KEY_PATH = base / ".ssh" / "key.pub"

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(ssh_config, name, value)
        for name in ("engine", "market"):
            if hasattr(hub.app.state, name):
                delattr(hub.app.state, name)
        self.temp.cleanup()

    def test_lifespan_lock_state_persistence_and_shutdown(self):
        async def scenario():
            with patch.object(grab_app, "DATA", self.data):
                async with grab_app.lifespan(hub.app):
                    engine, market = hub.app.state.engine, hub.app.state.market
                    self.assertIsNotNone(engine)
                    self.assertIsNone(market.context)
                    self.assertIsNone(market.page)
                    self.assertTrue((self.data / "worker.lock.db").is_file())
                    with self.assertRaises(sqlite3.OperationalError):
                        second = sqlite3.connect(self.data / "worker.lock.db", timeout=0)
                        try:
                            second.execute("BEGIN EXCLUSIVE")
                        finally:
                            second.close()
                    engine.save(phase="paused", attempts=7, message="integration")
                    self.assertEqual(engine.state["phase"], "paused")
                    connection = sqlite3.connect(self.data / "tasks.db")
                    try:
                        row = connection.execute("SELECT state FROM current WHERE id=1").fetchone()
                    finally:
                        connection.close()
                    self.assertEqual(json.loads(row[0])["attempts"], 7)
                    return engine, market

        engine, market = asyncio.run(scenario())
        self.assertIsNone(market.context)
        self.assertIsNone(market.driver)
        with self.assertRaises(sqlite3.ProgrammingError):
            engine.db.execute("SELECT 1")
        connection = sqlite3.connect(self.data / "worker.lock.db", timeout=0)
        try:
            connection.execute("BEGIN EXCLUSIVE")
        finally:
            connection.close()

    def test_ssh_endpoints_work_inside_the_unified_app(self):
        status, _, meta = asgi("GET", "/api/ssh/meta")
        self.assertEqual(status, 200)
        self.assertEqual(meta["service"], "autodl-toolkit")
        status, _, instances = asgi("GET", "/api/ssh/instances")
        self.assertEqual(status, 200)
        self.assertEqual(instances["instances"], [])
        status, _, job = asgi("GET", "/api/ssh/job", query="job_id=&since=0")
        self.assertEqual(status, 200)
        self.assertIsNone(job["job"])
        status, _, log = asgi("GET", "/api/ssh/log")
        self.assertEqual(status, 200)
        self.assertIn("path", log)
        status, _, payload = asgi("POST", "/api/ssh/jobs/init",
                                  {"mode": "new", "command": "hello", "name": ""}, PANEL)
        self.assertEqual(status, 400)
        status, _, payload = asgi("POST", "/api/ssh/job/answer",
                                  {"job_id": "missing", "prompt_id": "1", "value": True}, PANEL)
        self.assertEqual(status, 409)
        status, _, payload = asgi("POST", "/api/ssh/job/cancel", {"job_id": "missing"}, PANEL)
        self.assertEqual(status, 409)

    def test_unified_lifespan_cancels_an_ssh_prompt(self):
        from sshmgr import api
        from sshmgr.jobs import JobManager
        manager = JobManager()

        async def scenario():
            with patch.object(grab_app, "DATA", self.data), patch.object(api, "JOBS", manager):
                async with hub.app.router.lifespan_context(hub.app):
                    job = manager.start("test", "shutdown", lambda j: j.password("test prompt"))
                    async with asyncio.timeout(3):
                        while not job.snapshot()["prompt"]:
                            await asyncio.sleep(0.01)
                self.assertEqual(job.state, "cancelled")
                self.assertIsNone(job.prompt)
                self.assertTrue(job.finished_at)
        asyncio.run(scenario())


class LauncherIntegrationTests(unittest.TestCase):
    def test_dependency_checker_honors_pep440_and_markers(self):
        self.assertGreater(check_deps.compare("1.0.post1", "1.0"), 0)
        self.assertLess(check_deps.compare("1.0a1", "1.0b1"), 0)
        self.assertGreater(check_deps.compare("1.0rc1", "1.0a2"), 0)
        self.assertFalse(check_deps.satisfied("0.162.0.post1", "==", "0.162.0"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.txt"
            for installed, specifier, ok in (("1.0.post1", "==1.0", False), ("1.0a1", ">=1.0b1", False),
                    ("1.0rc1", ">=1.0a2", True), ("1.0.0", "==1.0", True), ("1.2.4", "~=1.2.3", True)):
                path.write_text(f"example{specifier}\nabsent; python_version < '2'\n", encoding="utf8")
                with self.subTest(installed=installed, specifier=specifier), patch.object(check_deps, "REQUIREMENTS", path), \
                        patch.object(check_deps.metadata, "version", return_value=installed) as version, patch("builtins.print"):
                    self.assertEqual(check_deps.main() == 0, ok)
                    version.assert_called_once_with("example")

    def test_requirements_are_satisfied_by_the_active_environment(self):
        self.assertEqual(check_deps.main(), 0)

    def test_launcher_checks_versions_before_installing(self):
        text = (ROOT / "Start-AutoDL-Toolkit.bat").read_text(encoding="utf-8")
        check = text.index("check_deps.py")
        install = text.index("pip install")
        self.assertLess(check, install)
        self.assertIn("if not errorlevel 1 goto check_browser", text)
        self.assertIn("-r requirements.txt", text)
        self.assertEqual(text.count("pip install"), 1)


def tearDownModule():
    LOOP.close()


if __name__ == "__main__":
    unittest.main()
