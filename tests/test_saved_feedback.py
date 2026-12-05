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

    def test_login_codes_are_clickable_but_excluded_from_copied_logs(self):
        page = self.page
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async text => { window.copied = text; }}
        })""")
        job = {"id": "device-login", "title": "登录", "state": "running", "events": []}
        lines = [
            ("secret", "Open https://auth.example.invalid/device?ref=TEST-LINK and enter this one-time code: ABCD-EFGH to continue."),
            ("secret", "设备验证码：728492。"),
            ("secret", "Enter the one-time code:"),
            ("secret", "J7K9P2"),
            ("secret", "Future login output: fixture/opaque!"),
            ("info", "再次使用 ABCD-EFGH、728492 和 J7K9P2"),
        ]
        job["events"] = [{"seq": i, "level": level, "text": text, "time": "12:00:00"}
                         for i, (level, text) in enumerate(lines, 1)]
        self.responses["job"] = (200, {"job": job})
        page.evaluate("data => SSH.showJob(data)", job)
        buttons = page.locator("#log .device-code-copy")
        self.assertIn("to continue.", page.locator("#log li").first.inner_text())
        link = page.locator("#log li a").first
        self.assertEqual(link.get_attribute("href"), "https://auth.example.invalid/device?ref=TEST-LINK")
        for code in ("ABCD-EFGH", "728492", "J7K9P2"):
            buttons.filter(has_text=code).click(timeout=3000)
            self.assertEqual(page.evaluate("window.copied"), code)
        page.locator("#copyLog").click()
        copied = page.evaluate("window.copied")
        for value in ("ABCD-EFGH", "728492", "J7K9P2", "fixture/opaque!", "TEST-LINK"):
            self.assertNotIn(value, copied)
        self.assertIn("再次使用 「已隐藏」、「已隐藏」 和 「已隐藏」", copied)

        page.locator("#clearLog").click()
        job["events"] = [{"seq": 7, "level": "info", "text": "结束 ABCD-EFGH", "time": "12:00:01"}]
        self.responses["job"] = (200, {"job": job})
        page.evaluate("data => SSH.showJob(data)", job)
        page.locator("#copyLog").click()
        self.assertEqual(page.evaluate("window.copied"), "[12:00:01] 结束 「已隐藏」")

    def test_startup_log_opens_while_loading_and_ignores_an_older_response(self):
        page = self.page
        pending = []
        page.route("**/api/ssh/log", lambda route: pending.append(route))
        opener = page.locator("#openLog")
        dialog = page.locator("#logDialog")
        status = dialog.get_by_role("status")
        with page.expect_request("**/api/ssh/log"):
            opener.click()
        expect(status).to_contain_text("正在读取")
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        with page.expect_request("**/api/ssh/log"):
            opener.click()
        pending[1].fulfill(status=503, json={"detail": "文件暂不可读"})
        expect(status).to_have_text("读取日志失败：文件暂不可读")
        with page.expect_event("requestfinished", predicate=lambda request: request.url.endswith("/api/ssh/log")):
            pending[0].fulfill(json={"path": "old.log", "content": "旧日志"})
        expect(status).to_have_text("读取日志失败：文件暂不可读")
        expect(dialog.locator("pre")).to_be_hidden()
        page.locator("#closeLog").click()
        with page.expect_request("**/api/ssh/log"):
            opener.click()
        pending[2].fulfill(json={"path": "current.log", "content": "最新日志"})
        expect(dialog.locator("pre")).to_have_text("最新日志")
        expect(status).to_have_text("current.log")

    def test_key_picker_restores_focus_on_cancel_and_respects_later_navigation(self):
        page = self.page
        self.responses["keys"] = (200, {"keys": ["alpha", "beta"], "selected": "alpha"})
        pending = []
        page.route("**/api/ssh/keys/select", lambda route: pending.append(route))
        page.locator("#openEnvironment").click()
        picker = page.locator("#keyPicker")
        picker.click()
        page.get_by_role("button", name="删除本地密钥 beta").click()
        page.locator("#cancelKeyDelete").press("Enter")
        expect(picker).to_be_focused()
        picker.press("Enter")
        with page.expect_request("**/api/ssh/keys/select"):
            page.get_by_role("radio", name="beta").check()
        expect(page.locator("#keyFeedback")).to_contain_text("正在更新")
        other = page.locator("#metaInfo button").first
        other.focus()
        pending[0].fulfill(status=409, json={"detail": "文件不可用"})
        expect(page.locator("#keyFeedback")).to_have_text("密钥操作失败：文件不可用")
        expect(other).to_be_focused()
        expect(picker).to_have_text("alpha")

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

    def test_group_editor_focus_collapsing_and_group_scoped_sort(self):
        page = self.page
        data = self.responses["instances"][1]
        group = {"id": "1" * 32, "name": "项目"}
        first = data["instances"][0]
        second = dict(first, terminal_id="b" * 64, name="第二台", group_id=group["id"])
        third = dict(first, terminal_id="c" * 64, name="第三台")
        first["group_id"] = group["id"]
        data.update(groups=[group], instances=[first, second, third])
        page.evaluate("SSH.loadInstances()")
        section = page.locator(".instance-group").first
        header = section.locator(".group-toggle")
        expect(header).to_contain_text("项目2")
        header.click()
        page.reload()
        expect(header).to_have_attribute("aria-expanded", "false")
        header.click()
        expect(section.locator("li")).to_have_count(2)
        requests = []

        def reorder(route):
            requests.append(route.request.post_data_json)
            data["instances"] = [second, first, third]
            route.fulfill(json={"order": [i["terminal_id"] for i in data["instances"]]})

        page.route("**/api/ssh/instances/move", reorder)
        grip = section.locator(".sort-grip").last
        grip.press("ArrowUp")
        expect(section.locator(".instance-head strong").first).to_have_text("第二台")
        self.assertEqual(requests, [{"instance_id": second["terminal_id"], "anchor_id": first["terminal_id"],
                                    "placement": "before", "within_group": True}])
        row = section.locator("li").first
        row.get_by_role("button", name="移动分组").click()
        page.locator("#groupChoice").select_option("")
        self.responses["instances/group"] = (409, {"detail": "目标分组已删除，请刷新后重试。"})
        page.locator("#groupSubmit").click()
        expect(page.locator("#groupError")).to_contain_text("目标分组已删除")
        page.locator("#groupCancel").click()
        expect(row.get_by_role("button", name="移动分组")).to_be_focused()
        expect(page.locator(".instance-group").last.locator(".sort-grip")).to_be_hidden()

    def test_stop_warning_expires_but_action_failure_remains_until_dismissed(self):
        self.responses["tunnel/stop"] = (200, {"stopped": False, "messages": [
            {"level": "warn", "text": "没有找到管理器为该实例启动、且仍在运行的隧道进程。"}]})
        stop = self.row.get_by_role("button", name="停止隧道")
        feedback = self.page.locator("#listFeedback")
        stop.click()
        expect(feedback).to_contain_text("没有找到")
        expect(self.page.locator("#listNotice")).to_have_attribute("data-tone", "warn")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()

        stop.click()
        expect(feedback).to_contain_text("没有找到")
        self.page.clock.fast_forward(2000)
        self.responses["tunnel/stop"] = (409, {"detail": "无法停止隧道"})
        stop.click()
        expect(feedback).to_have_text("无法停止隧道")
        expect(self.page.locator("#listNotice")).to_have_attribute("data-tone", "fail")
        self.page.clock.fast_forward(6000)
        expect(feedback).to_be_visible()
        self.page.get_by_role("button", name="关闭操作提示").press("Enter")
        expect(feedback).to_be_hidden()
        expect(self.page.get_by_role("button", name="刷新")).to_be_focused()

    def test_orphan_notice_uses_only_the_action_shown_and_survives_transient_feedback(self):
        data = self.responses["instances"][1]
        stale = {"name": "expired.pid", "pid": None, "running": False}
        live = {"name": "running.pid", "pid": 4820, "running": True}
        data["orphans"] = [stale]
        self.page.evaluate("SSH.loadInstances()")
        notice = self.page.locator("#orphanNotice")
        button = notice.get_by_role("button")
        expect(notice).to_contain_text("1 条过期隧道记录待清理")
        expect(button).to_have_text("清理记录")
        for width in (1440, 320):
            self.page.set_viewport_size({"width": width, "height": 900})
            box = notice.bounding_box()
            label = self.page.locator("#orphanText").bounding_box()
            action = button.bounding_box()
            self.assertLessEqual(box["height"], 56)
            self.assertLessEqual(label["x"] + label["width"], action["x"])
            self.assertLessEqual(action["x"] + action["width"], box["x"] + box["width"])
        calls = []

        def cleanup(route):
            path = urlsplit(route.request.url).path
            calls.append((route.request.method, path))
            data["orphans"] = [live] if path.endswith("/clean") else []
            route.fulfill(json={"messages": [{"level": "ok", "text": "清理完成"}]})

        self.page.route("**/api/ssh/orphans/*", cleanup)
        button.press("Enter")
        feedback = self.page.locator("#listFeedback")
        expect(feedback).to_have_text("清理完成")
        expect(self.page.locator("#listNotice")).to_have_attribute("data-tone", "ok")
        expect(button).to_have_text("停止并清理")
        expect(notice).to_contain_text("1 条遗留隧道仍在运行（PID 4820）")
        self.page.clock.fast_forward(3000)
        expect(feedback).to_be_hidden()
        expect(notice).to_be_visible()

        data["orphans"].append(stale)
        self.page.evaluate("SSH.loadInstances()")
        expect(notice).to_contain_text("PID 4820），1 条过期隧道记录待清理")
        button.click()
        expect(notice).to_be_hidden()
        self.assertEqual(calls, [("POST", "/api/ssh/orphans/clean"), ("POST", "/api/ssh/orphans/stop")])

        data["orphans"] = [{"name": "unknown.pid", "pid": None, "running": False, "status_unknown": True}]
        self.page.evaluate("SSH.loadInstances()")
        expect(notice).to_contain_text("1 条隧道记录状态待核实")
        expect(notice.get_by_role("button")).to_have_count(0)

    def test_poll_during_cleanup_keeps_button_disabled_and_failure_can_be_retried(self):
        self.responses["instances"][1]["orphans"] = [{"name": "expired.pid", "pid": None, "running": False}]
        self.page.evaluate("SSH.loadInstances()")
        pending = []
        self.page.route("**/api/ssh/orphans/clean", lambda route: pending.append(route))
        button = self.page.get_by_role("button", name="清理记录")
        button.click()
        self.page.evaluate("SSH.loadInstances()")
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("aria-busy", "true")
        pending.pop().fulfill(status=409, json={"detail": "清理失败，请重试"})
        expect(self.page.locator("#listFeedback")).to_have_text("清理失败，请重试")
        expect(button).to_be_enabled()
        self.page.clock.fast_forward(4000)
        expect(self.page.get_by_role("button", name="关闭操作提示")).to_be_visible()
        expect(button).to_be_visible()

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
