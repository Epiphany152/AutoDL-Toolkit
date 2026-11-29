"""Frontend composition, compatibility assets and native transition contracts."""
import asyncio
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hub  # noqa: E402

LOOP = asyncio.new_event_loop()


def asgi(method, path):
    payload = b""
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode("utf-8"), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"127.0.0.1:8765"), (b"content-length", b"0")],
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765)}
    sent = []
    body_sent = False
    finished = asyncio.Event()

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            finished.set()

    LOOP.run_until_complete(hub.app(scope, receive, send))
    start = next(item for item in sent if item["type"] == "http.response.start")
    headers = {key.decode("latin-1").casefold(): value.decode("latin-1")
               for key, value in start["headers"]}
    data = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
    return start["status"], headers, data


def body(path):
    status, _, data = asgi("GET", path)
    return status, data.decode("utf-8")


def navigation(page):
    return re.search(r'<nav class="hub-nav".*?</nav>', page, re.DOTALL).group(0)


class PageCompositionTests(unittest.TestCase):
    def test_grab_page_navigation_assets_and_business_dom(self):
        status, page = body("/")
        self.assertEqual(status, 200)
        self.assertIn('data-page="grab"', page)
        self.assertNotIn("<!-- SHARED_NAV -->", page)
        self.assertNotIn("{{", page)
        self.assertEqual(page.count('class="hub-nav"'), 1)
        self.assertEqual(page.count('class="hub-nav-indicator"'), 1)
        self.assertIn('data-page-link="grab" href="/" aria-current="page"', page)
        self.assertNotIn('data-page-link="ssh" href="/ssh" aria-current="page"', page)
        for asset in ("theme.css", "base.css", "components.css", "navigation.css", "transitions.css", "transitions.js"):
            self.assertIn(f'/assets/shared/{asset}', page)
        for asset in ("/assets/grab/grab.css", "/static/i18n.js", "/static/panel.js"):
            self.assertIn(asset, page)
        for element_id in ("form", "mode", "region", "source", "gpu", "models", "image", "scheduleMode",
                           "preview", "start", "statusCard", "stop", "resume", "resolve", "login", "language"):
            self.assertIn(f'id="{element_id}"', page)

    def test_ssh_page_navigation_assets_and_business_dom(self):
        status, page = body("/ssh")
        self.assertEqual(status, 200)
        self.assertIn('data-page="ssh"', page)
        self.assertNotIn("<!-- SHARED_NAV -->", page)
        self.assertEqual(page.count('class="hub-nav-indicator"'), 1)
        self.assertIn('data-page-link="ssh" href="/ssh" aria-current="page"', page)
        self.assertNotIn('data-page-link="grab" href="/" aria-current="page"', page)
        for asset in ("/assets/ssh/ssh.css", "/assets/ssh/ssh.js", "/assets/ssh/ssh-job.js"):
            self.assertIn(asset, page)
        self.assertLess(page.index('/assets/ssh/ssh.js"'), page.index('/assets/ssh/ssh-job.js"'))
        for element_id in ("metaInfo", "instances", "initForm", "command", "startInit", "jobCard", "log",
                           "passwordForm", "deleteDialog", "stopOrphans", "openLog", "logDialog"):
            self.assertIn(f'id="{element_id}"', page)

    def test_navigation_structure_is_identical_after_active_state_normalization(self):
        with patch.object(hub, "PAGES", {"grab": hub.PAGES["grab"], "ssh": hub.PAGES["ssh"]}):
            grab = navigation(body("/")[1])
            ssh = navigation(body("/ssh")[1])
        normalize = lambda text: re.sub(r'\s*<span class="hub-nav-indicator"[^>]*></span>', "",
                                        text.replace(' aria-current="page"', ""))
        self.assertEqual(normalize(grab), normalize(ssh))

    def test_missing_or_duplicate_navigation_marker_is_an_error(self):
        with patch.dict(hub.PAGES, {"grab": ROOT / "frontend" / "shared" / "navigation.html"}):
            with self.assertRaises(RuntimeError):
                hub.render_page("grab")


class AssetResponseTests(unittest.TestCase):
    def assert_asset(self, path, *markers):
        status, content = body(path)
        self.assertEqual(status, 200, path)
        for marker in markers:
            self.assertIn(marker, content, path)
        return content

    def test_shared_assets_and_transition_contract(self):
        for asset, marker in (("theme.css", "--brand"), ("base.css", "min-height"),
                              ("components.css", ".card"), ("navigation.css", ".hub-nav")):
            self.assert_asset("/assets/shared/" + asset, marker)
        for path in ("/", "/ssh"):
            _, page = body(path)
            opt_in = "@view-transition { navigation: auto; }"
            self.assertEqual(page.count(opt_in), 1, path)
            self.assertLess(page.index(opt_in), page.index('rel="stylesheet"'))
        transitions = self.assert_asset("/assets/shared/transitions.css",
                                        "page-content", "nav-active", "to-ssh", "to-grab",
                                        "prefers-reduced-motion")
        self.assertIn("var(--ease-page)", transitions)
        self.assert_asset("/assets/shared/theme.css", "--ease-page: cubic-bezier")
        script = self.assert_asset("/assets/shared/transitions.js", "pageswap", "pagereveal", "viewTransition")
        self.assertIn("event.activation", script)
        self.assertNotIn("preventDefault", script)
        self.assertNotIn("fetch(", script)

    def test_transition_direction_mapping(self):
        """Old/new snapshot animation names must match the travel direction."""
        css = self.assert_asset("/assets/shared/transitions.css")
        pairs = {
            "to-ssh": ("page-ssh-out", "page-ssh-in"),
            "to-grab": ("page-ssh-out-reverse", "page-ssh-in-reverse"),
        }
        for direction, (old, new) in pairs.items():
            for kind, expected in (("old", old), ("new", new)):
                pattern = (r":active-view-transition-type\(" + direction + r"\)"
                           r"::view-transition-" + kind + r"\(page-content\)\s*\{\s*"
                           r"animation-name:\s*([\w-]+);")
                match = re.search(pattern, css)
                self.assertIsNotNone(match, f"缺少 {direction} 的 {kind} 映射")
                self.assertEqual(match.group(1), expected,
                                 f"{direction} 的 {kind} 快照动画写反：{match.group(1)} != {expected}")
        keyframes = {
            "page-ssh-out": r"@keyframes page-ssh-out\s*\{\s*to\s*\{[^}]*translateX\(-24px\)",
            "page-ssh-in": r"@keyframes page-ssh-in\s*\{\s*from\s*\{[^}]*translateX\(24px\)",
            "page-ssh-out-reverse": r"@keyframes page-ssh-out-reverse\s*\{\s*to\s*\{[^}]*translateX\(24px\)",
            "page-ssh-in-reverse": r"@keyframes page-ssh-in-reverse\s*\{\s*from\s*\{[^}]*translateX\(-24px\)",
        }
        for name, pattern in keyframes.items():
            self.assertRegex(css, pattern, f"{name} 的方向定义不符")

    def test_business_assets_and_no_cache(self):
        self.assert_asset("/assets/grab/grab.css", ".layout", "#models", ".status")
        self.assert_asset("/assets/grab/panel.js", 'fetch("/api/"', "scheduleConfig", "setInterval")
        self.assert_asset("/assets/ssh/ssh.css", ".ssh-page", ".job-card", "prefers-reduced-motion")
        self.assert_asset("/assets/ssh/ssh.js", "/api/ssh/instances", "/api/ssh/jobs/init")
        self.assert_asset("/assets/ssh/ssh-job.js", "/api/ssh/job", "passwordForm")
        status, headers, _ = asgi("GET", "/assets/shared/theme.css")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-cache")

    def test_legacy_grab_assets(self):
        self.assert_asset("/static/style.css", "/assets/shared/theme.css", "/assets/grab/grab.css")
        self.assert_asset("/static/panel.js", 'api("task")')
        for path in ("/static/i18n.js", "/static/translations.json"):
            status, _, data = asgi("GET", path)
            self.assertEqual(status, 200)
            source = "i18n.js" if path.endswith("i18n.js") else "translations.json"
            self.assertEqual(data, (ROOT / "grab" / "extension" / source).read_bytes())
        status, translations = body("/static/translations.json")
        self.assertEqual(status, 200)
        self.assertIsInstance(json.loads(translations), dict)

    def test_legacy_ssh_assets(self):
        self.assert_asset("/hub/hub.css", "/assets/shared/navigation.css", "/assets/ssh/ssh.css")
        self.assert_asset("/hub/ssh.js", "/api/ssh/instances")
        self.assert_asset("/hub/ssh-job.js", "/api/ssh/job")
        status, legacy_page = body("/hub/ssh.html")
        self.assertEqual(status, 200)
        self.assertIn('data-page-link="ssh"', legacy_page)

    def test_existing_api_schema_still_contains_grab_ssh_and_bridge(self):
        status, schema_text = body("/openapi.json")
        self.assertEqual(status, 200)
        paths = json.loads(schema_text)["paths"]
        expected = {"/api/task", "/api/start", "/api/ssh/meta", "/api/ssh/jobs/init",
                    "/api/ssh/job/cancel", "/bridge/connect", "/bridge/next", "/bridge/reply"}
        self.assertTrue(expected.issubset(paths))


def tearDownModule():
    LOOP.close()


if __name__ == "__main__":
    unittest.main()
