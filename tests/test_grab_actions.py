"""Exercise GPU task controls in a browser with every request routed to a fixture."""
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import Error, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


class GrabActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        chromium = cls.enterClassContext(sync_playwright()).chromium
        channel = "msedge" if os.name == "nt" and not Path(chromium.executable_path).is_file() else None
        try:
            cls.browser = chromium.launch(channel=channel)
        except Error as error:
            if "doesn't exist" in str(error) or "is not found" in str(error):
                raise unittest.SkipTest("需要 Chromium 或 Edge") from error
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(locale="zh-CN", reduced_motion="reduce")
        self.addCleanup(self.page.close)
        self.task = {"name": "order-A", "phase": "review", "attempts": 1, "message": "待核对",
                     "browser_mode": "dedicated", "settings": {"gpu": ["fixture"], "image": "fixture",
                     "count": 1, "interval": 30, "account": "fixture", "schedule": {"mode": "immediate"}}}
        self.posts = []
        self.dialogs = []
        self.page.on("dialog", lambda dialog: (self.dialogs.append(dialog.type), dialog.dismiss()))
        self.page.route("**/*", self.serve)
        self.page.goto("http://toolkit.test/")
        self.button = self.page.locator("#resolve")
        self.dialog = self.page.locator("#reviewDialog")
        expect(self.button).to_be_visible()

    def serve(self, route):
        url = urlsplit(route.request.url)
        if url.hostname != "toolkit.test":
            return route.abort()
        if url.path == "/api/task":
            return route.fulfill(json=self.task)
        if url.path.startswith("/api/"):
            self.posts.append((url.path, route.request.post_data_json, route))
            return
        assets = {"/": ROOT / "frontend/grab/index.html", "/static/panel.js": ROOT / "frontend/grab/panel.js",
                  "/static/i18n.js": ROOT / "grab/extension/i18n.js",
                  "/static/translations.json": ROOT / "grab/extension/translations.json"}
        path = assets.get(url.path, ROOT / "frontend" / url.path.removeprefix("/assets/"))
        if not path.is_file():
            return route.abort()
        return route.fulfill(path=path)

    def test_empty_model_list_can_be_translated_and_reloaded(self):
        page = self.page
        self.task.update(phase="idle")
        page.evaluate("poll()")
        options = {"account": "fixture", "gpus": []}
        page.route("**/api/options", lambda route: route.fulfill(json=options))
        page.route("**/api/regions?*", lambda route: route.fulfill(json=[]))
        page.locator("#load").click()
        expect(page.locator("#models")).to_have_text("当前账号暂无可选显卡型号。")
        page.locator("#language").select_option("en")
        expect(page.locator("#models")).to_have_text("No GPU models are available for this account.")
        expect(page.locator("#feedback")).to_contain_text("No models found")
        expect(page.locator("#feedback")).to_have_attribute("data-tone", "info")
        options["gpus"] = ["GPU A", "GPU B"]
        page.locator("#load").click()
        expect(page.locator("#models input")).to_have_count(2)
        expect(page.locator("#models > span")).to_have_count(0)
        expect(page.locator("#feedback")).to_have_text("GPU models loaded for the current account.")

    def test_cancel_escape_and_task_replacement_never_resolve_an_order(self):
        self.button.click()
        expect(self.dialog).to_be_visible()
        expect(self.dialog.locator("[value=cancel]")).to_be_focused()
        self.dialog.get_by_text("取消", exact=True).click()
        self.button.click()
        self.page.keyboard.press("Escape")
        expect(self.dialog).to_be_hidden()
        for update in ({"name": "order-B"}, {"review_busy": True}):
            self.button.click()
            expect(self.dialog).to_be_visible()
            self.task.update(update)
            self.page.evaluate("poll()")
            expect(self.dialog).to_be_hidden()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.dialogs, [])

    def test_pending_action_error_and_success_with_delayed_status_read(self):
        self.page.locator("#language").select_option("en")
        self.button.click()
        expect(self.dialog.get_by_text("Cancel", exact=True)).to_be_visible()
        with self.page.expect_request("**/api/resolve"):
            self.dialog.get_by_text("End local task", exact=True).click()
        expect(self.button).to_have_attribute("aria-busy", "true")
        expect(self.button).to_be_disabled()
        self.page.locator("#confirmReview").dispatch_event("click")
        self.assertEqual([(p, b) for p, b, _ in self.posts], [("/api/resolve", {"name": "order-A"})])
        pending_reads = []
        self.page.route("**/api/task", lambda route: pending_reads.append(route))
        self.posts[-1][2].fulfill(status=409, json={"detail": "fixture error"})
        expect(self.page.locator("#feedback")).to_have_text("fixture error")
        expect(self.page.locator("#feedback")).to_have_attribute("data-tone", "error")
        expect(self.button).to_be_enabled()
        self.assertIsNone(self.button.get_attribute("aria-busy"))

        self.button.click()
        with self.page.expect_request("**/api/resolve"):
            self.dialog.locator("#confirmReview").click()
        self.task.update(phase="stopped")
        self.posts[-1][2].fulfill(json=self.task)
        expect(self.page.locator("#statusCard")).to_have_attribute("data-phase", "stopped")
        expect(self.button).to_be_hidden()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.dialogs, [])
        self.page.unroute("**/api/task")
        for route in pending_reads:
            route.fulfill(json=self.task)
