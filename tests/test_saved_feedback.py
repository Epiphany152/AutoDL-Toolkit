"""用临时浏览器和模拟接口检查已保存实例的提示寿命。"""
import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error, expect, sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


class SavedFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        chromium = cls.enterClassContext(sync_playwright()).chromium
        channel = None
        if os.name == "nt" and not Path(chromium.executable_path).is_file():
            channel = "msedge"
        try:
            cls.browser = chromium.launch(channel=channel)
        except Error as error:
            if "doesn't exist" in str(error) or "is not found" in str(error):
                raise unittest.SkipTest("本机未安装测试用 Chromium 或 Edge") from error
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(reduced_motion="reduce")
        self.addCleanup(self.page.close)
        self.page.clock.install(time=1700000000000)
        self.page.clock.pause_at(1700000001000)
        instance = {"terminal_id": "a" * 64, "name": "测试机", "user": "root",
                    "host": "fixture.invalid", "port": 2222, "proxy_port": 7897, "tunnel": {"running": False}}
        self.responses = {
            "meta": (200, {"tools_ready": True, "alias": "autodl-current"}),
            "instances": (200, {"instances": [instance]}), "job": (200, {"job": None}),
        }
        self.page.route("**/*", self.serve)
        self.page.goto("http://toolkit.test/ssh")
        self.row = self.page.locator("#instances li")
        expect(self.row).to_have_count(1)

    def serve(self, route):
        url = urlsplit(route.request.url)
        if url.hostname != "toolkit.test":
            return route.abort()
        if url.path.startswith("/api/ssh/"):
            status, data = self.responses.get(url.path.removeprefix("/api/ssh/"), (404, {}))
            return route.fulfill(status=status, json=data)
        asset = "ssh/index.html" if url.path == "/ssh" else url.path.removeprefix("/assets/")
        route.fulfill(path=FRONTEND / asset)

    def test_card_distinguishes_local_process_and_remote_proxy_after_reconnect(self):
        self.row.get_by_role("button", name="连接信息").click()
        details = self.row.locator(".instance-info")
        local_address = details.locator('dt:text-is("本机 Clash") + dd')
        remote_address = details.locator('dt:text-is("远端代理") + dd')
        expect(self.row.locator(".tag.off")).to_have_text("本机隧道进程未运行")
        expect(local_address).to_have_text("127.0.0.1:7897")
        expect(remote_address).to_have_text("127.0.0.1:7897")

        instance = self.responses["instances"][1]["instances"][0]
        instance.update(tunnel={"running": True, "pid": 1234}, remote_proxy_port=17897)
        self.page.get_by_role("button", name="刷新").click()
        active = self.row.locator(".tag.on")
        expect(active).to_have_text("本机隧道进程运行中 · PID 1234")
        expect(active).to_have_attribute("title", "刷新会检查本机 SSH 进程。点击「连接」可检查远端代理是否可用。")
        expect(remote_address).to_have_text("127.0.0.1:17897")
        expect(local_address).to_have_text("127.0.0.1:7897")

    def test_tunnel_warning_replaced_by_error_gets_new_three_seconds(self):
        self.responses["tunnel/stop"] = (200, {"stopped": False, "messages": [
            {"level": "warn", "text": "没有找到管理器为该实例启动、且仍在运行的隧道进程。"}]})
        stop = self.row.get_by_role("button", name="停止隧道")
        feedback = self.page.locator("#listFeedback")
        stop.click()
        expect(feedback).to_contain_text("没有找到")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()

        stop.click()
        expect(feedback).to_contain_text("没有找到")
        self.page.clock.fast_forward(2000)
        self.responses["tunnel/stop"] = (409, {"detail": "无法停止隧道"})
        stop.click()
        expect(feedback).to_have_text("无法停止隧道")
        self.page.clock.fast_forward(2999)
        expect(feedback).to_be_visible()
        self.page.clock.fast_forward(1)
        expect(feedback).to_be_hidden()

    def test_terminal_result_survives_redraw_until_original_deadline(self):
        feedback = self.row.locator(".terminal-feedback")
        for status, reply, message in ((409, {"detail": "实例离线"}, "实例离线"),
                                       (200, {"key_verified": True}, "SSH 连接检查通过")):
            with self.subTest(status=status):
                self.responses["instances/terminal"] = (status, reply)
                self.row.get_by_role("button", name="终端", exact=True).click()
                expect(feedback).to_contain_text(message)
                self.page.clock.fast_forward(2000)
                self.responses["instances"][1]["instances"][0]["name"] += "A"
                self.page.evaluate("SSH.loadInstances()")
                expect(feedback).to_contain_text(message)
                self.page.clock.fast_forward(1000)
                expect(feedback).to_be_hidden()

    def test_slow_terminal_remains_busy_after_progress_message_expires(self):
        pending = []
        self.page.route("**/api/ssh/instances/terminal", lambda route: pending.append(route))
        terminal = self.row.get_by_role("button", name="终端", exact=True)
        feedback = self.row.locator(".terminal-feedback")
        terminal.click()
        expect(feedback).to_contain_text("正在检查")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()
        expect(terminal).to_be_disabled()
        pending.pop().fulfill(json={"key_verified": False})
        expect(terminal).to_be_enabled()
        expect(feedback).to_contain_text("SSH 服务已响应")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()

    def test_repeated_poll_errors_only_redisplay_on_retry_or_new_failure(self):
        feedback = self.page.locator("#listFeedback")
        healthy = self.responses["instances"]
        self.responses["instances"] = (503, {"detail": "服务暂不可用"})
        self.page.evaluate("SSH.loadInstances()")
        expect(feedback).to_have_text("服务暂不可用")
        self.page.clock.fast_forward(3000)
        self.page.evaluate("SSH.loadInstances()")
        expect(feedback).to_be_hidden()
        self.page.get_by_role("button", name="刷新").click()
        expect(feedback).to_have_text("服务暂不可用")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()
        self.responses["instances"] = healthy
        self.page.evaluate("SSH.loadInstances()")
        self.responses["instances"] = (503, {"detail": "服务暂不可用"})
        self.page.evaluate("SSH.loadInstances()")
        expect(feedback).to_have_text("服务暂不可用")
