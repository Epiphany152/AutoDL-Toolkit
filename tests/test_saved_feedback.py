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
        expect(header).to_have_accessible_name("项目 2 个实例")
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
        page.get_by_role("combobox", name="目标分组").click()
        page.get_by_role("option", name="未分组").click()
        self.responses["instances/group"] = (409, {"detail": "目标分组已删除，请刷新后重试。"})
        page.locator("#groupSubmit").click()
        expect(page.locator("#groupError")).to_contain_text("目标分组已删除")
        page.locator("#groupCancel").click()
        expect(row.get_by_role("button", name="移动分组")).to_be_focused()
        expect(page.locator(".instance-group").last.locator(".sort-grip")).to_be_visible()

    def test_group_animation_reverses_at_content_height_and_excludes_collapsed_controls(self):
        page = self.page
        data = self.responses["instances"][1]
        base = data["instances"][0]
        group_id = "1" * 32
        data.update(groups=[{"id": group_id, "name": "训练"}], instances=[
            dict(base, terminal_id=f"{i:064x}", group_id=group_id) for i in range(5)])
        page.evaluate("SSH.loadInstances()")
        section = page.locator(".instance-group").first
        header = section.locator(".group-toggle")
        panel = page.locator("#" + header.get_attribute("aria-controls"))
        rows = section.locator(".instance")
        rows.first.get_by_role("button", name="连接信息").click()
        self.assertGreater(rows.first.bounding_box()["height"], rows.last.bounding_box()["height"])
        full_height = panel.bounding_box()["height"]
        self.assertGreater(full_height, page.locator("#instances").bounding_box()["height"])

        page.emulate_media(reduced_motion="no-preference")
        # 在真实 CSS 过渡的中点取样，然后在同一个渲染周期内多次反向。
        middle = header.evaluate("""toggle => {
            const panel = document.getElementById(toggle.getAttribute("aria-controls"));
            toggle.click();
            for (const anim of panel.getAnimations()) anim.currentTime = anim.effect.getTiming().duration / 2;
            const sample = [panel.getBoundingClientRect().height, Number(getComputedStyle(panel).opacity)];
            for (let i = 0; i < 4; i++) {
                toggle.click();
                panel.getBoundingClientRect();
            }
            return sample;
        }""")
        self.assertTrue(0 < middle[0] < full_height, middle)
        self.assertTrue(0 < middle[1] < 1, middle)
        expect(header).to_have_attribute("aria-expanded", "false")
        expect(panel).to_have_css("height", "0px")
        expect(header).to_be_focused()
        rows.first.locator(".group-move").evaluate("button => button.focus()")
        expect(header).to_be_focused()
        page.keyboard.press("Tab")
        expect(section.locator(".group-manage")).to_be_focused()

        page.emulate_media(reduced_motion="reduce")
        header.press("Enter")
        self.assertAlmostEqual(panel.bounding_box()["height"], full_height, delta=0.5)
        self.assertEqual(panel.evaluate("p => p.getAnimations().length"), 0)
        empty = page.locator(".instance-group").last.locator(".group-toggle")
        empty.press("Enter")
        page.reload()
        expect(empty).to_have_attribute("aria-expanded", "false")
        expect(header).to_have_attribute("aria-expanded", "true")

    def drag_grip_to(self, grip, target, height_fraction=0.5):
        grip.hover()
        self.page.mouse.down()
        box = target.bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] * height_fraction, steps=5)
        self.page.clock.run_for(48)

    def test_group_drag_moves_into_collapsed_empty_and_populated_groups_then_sorts(self):
        page = self.page
        page.set_viewport_size({"width": 1440, "height": 1000})
        data = self.responses["instances"][1]
        first = {"id": "1" * 32, "name": "项目"}
        second = {"id": "2" * 32, "name": "归档"}
        moving = data["instances"][0]
        moving["group_id"] = first["id"]
        other = dict(moving, terminal_id="b" * 64, name="第二台", group_id=None)
        data.update(groups=[first, second], instances=[moving, other])
        page.evaluate("SSH.loadInstances()")
        writes = []

        def move(route):
            body = route.request.post_data_json
            writes.append(body)
            if "group_id" in body:
                moving["group_id"] = body["group_id"]
            else:
                data["instances"] = [other, moving]
            route.fulfill(json={"order": [item["terminal_id"] for item in data["instances"]]})

        page.route("**/api/ssh/instances/group", move)
        page.route("**/api/ssh/instances/move", move)
        source, archive, ungrouped = page.locator(".instance-group").all()
        archive.locator(".group-toggle").click()
        self.drag_grip_to(source.locator(".sort-grip"), archive.locator(".group-toggle"))
        expect(page.locator(".is-drop-target .group-title")).to_have_text("归档")
        expect(page.locator(".group-drop-hint")).to_contain_text("松开移入「归档」")
        self.assertEqual(writes, [])
        page.mouse.up()
        expect(archive.locator(".group-count")).to_have_text("1 个实例")
        expect(source.locator(".group-count")).to_have_text("0 个实例")
        expect(page.locator(".group-drop-hint")).to_have_count(0)
        page.reload()
        expect(archive.locator(".group-toggle")).to_have_attribute("aria-expanded", "false")
        archive.locator(".group-toggle").click()
        expect(archive.locator(".instance-head strong")).to_have_text(moving["name"])
        self.drag_grip_to(archive.locator(".sort-grip"), ungrouped.locator(".instance"))
        page.mouse.up()
        names = ungrouped.locator(".instance-head strong")
        expect(names).to_have_text([moving["name"], other["name"]])
        self.drag_grip_to(ungrouped.locator(".sort-grip").first, ungrouped.locator(".instance").last, 0.8)
        page.mouse.up()
        expect(names).to_have_text([other["name"], moving["name"]])
        self.assertEqual(writes, [
            {"instance_id": moving["terminal_id"], "group_id": second["id"]},
            {"instance_id": moving["terminal_id"], "group_id": None},
            {"instance_id": moving["terminal_id"], "anchor_id": other["terminal_id"],
             "placement": "after", "within_group": True},
        ])

    def test_group_drag_releases_while_list_requests_are_pending(self):
        page = self.page
        page.set_viewport_size({"width": 1440, "height": 1000})
        data = self.responses["instances"][1]
        item = data["instances"][0]
        first = {"id": "1" * 32, "name": "训练"}
        second = {"id": "2" * 32, "name": "归档"}
        data["groups"] = [first, second]
        page.evaluate("SSH.loadInstances()")
        training, archive, ungrouped = page.locator(".instance-group").all()

        reads = []

        def cancel_pending_reads():
            while reads:
                reads.pop().abort()

        self.addCleanup(cancel_pending_reads)
        list_url = "**/api/ssh/instances"
        move_url = "**/api/ssh/instances/group"
        page.route(list_url, lambda route: reads.append(route))
        self.responses["instances/group"] = (200, {"ok": True})
        with page.expect_request(list_url):
            page.evaluate("() => { window.beforeGroupMove = SSH.loadInstances(); }")

        for source, target, group in [(ungrouped, training, first), (training, archive, second)]:
            self.drag_grip_to(source.locator(".sort-grip"), target.locator(".group-toggle"))
            expect(page.locator(".is-drop-target .group-title")).to_have_text(group["name"])
            with page.expect_request(move_url) as move, page.expect_request(list_url):
                page.mouse.up()
            self.assertEqual(move.value.post_data_json, {"instance_id": item["terminal_id"], "group_id": group["id"]})
            expect(target.locator(".instance-head strong")).to_have_text(item["name"])
            expect(source.locator(".instance")).to_have_count(0)

        self.assertEqual(len(reads), 3)
        reads.pop(1).fulfill(json=dict(data, instances=[dict(item, group_id=first["id"])]))
        reads.pop().fulfill(json=dict(data, instances=[dict(item, group_id=second["id"], name="服务端名称")]))
        expect(archive.locator(".instance-head strong")).to_have_text("服务端名称")
        # 移动前的快照最后返回，等待该请求的前端处理完成再核对界面。
        reads.pop().fulfill(json=data)
        page.evaluate("window.beforeGroupMove")
        expect(archive.locator(".instance-head strong")).to_have_text("服务端名称")
        expect(ungrouped.locator(".instance")).to_have_count(0)

    def test_group_drag_autoscroll_cancel_and_rejected_drop(self):
        page = self.page
        page.set_viewport_size({"width": 1280, "height": 800})
        data = self.responses["instances"][1]
        expect(self.row.locator(".sort-grip")).to_be_hidden()
        groups = [{"id": f"{i:032x}", "name": f"项目 {i}"} for i in range(14)]
        item = data["instances"][0]
        item["group_id"] = groups[0]["id"]
        data["groups"] = groups
        page.evaluate("SSH.loadInstances()")
        source = page.locator(".instance-group").first
        target = page.locator(".instance-group").nth(1).locator(".group-toggle")
        grip = source.locator(".sort-grip")
        writes = []
        page.on("request", lambda r: writes.append(r.post_data_json) if r.method == "POST" else None)
        self.responses["instances/group"] = (409, {"detail": "目标分组已删除，请刷新后重试。"})

        self.drag_grip_to(grip, page.locator("#instances"), 0.99)
        page.clock.run_for(2200)
        expect(page.locator(".instance-group").last.locator(".group-toggle")).to_be_in_viewport(ratio=1)
        page.keyboard.press("Escape")
        page.mouse.up()
        expect(page.locator(".is-sorting, .is-drop-target, .group-drop-hint")).to_have_count(0)
        self.drag_grip_to(grip, target)
        expect(page.locator(".group-drop-hint")).to_be_visible()
        page.mouse.move(1, 1)
        page.mouse.up()
        expect(page.locator(".is-sorting, .is-drop-target, .group-drop-hint")).to_have_count(0)
        self.assertEqual(writes, [])
        self.drag_grip_to(grip, target)
        page.mouse.up()
        expect(page.locator("#listFeedback")).to_contain_text("目标分组已删除")
        expect(source.locator(".instance-head strong")).to_have_text(item["name"])
        expect(page.locator(".is-sorting, .is-drop-target, .group-drop-hint")).to_have_count(0)
        self.assertEqual(writes, [{"instance_id": item["terminal_id"], "group_id": groups[1]["id"]}])

    def test_group_manage_expands_inline_and_preserves_editing_during_refresh(self):
        page = self.page
        data = self.responses["instances"][1]
        data["groups"] = [{"id": "1" * 32, "name": "训练"}, {"id": "2" * 32, "name": "归档"}]
        page.evaluate("SSH.loadInstances()")
        first, second, _ = page.locator(".instance-group").all()
        manage = first.locator(".group-manage")
        first.locator(".group-toggle").click()
        page.emulate_media(reduced_motion="no-preference")
        mid_height, mid_opacity = manage.evaluate("""button => {
            button.click();
            const editor = document.getElementById("groupEditor");
            for (const anim of editor.getAnimations()) anim.currentTime = anim.effect.getTiming().duration / 2;
            return [editor.getBoundingClientRect().height, Number(getComputedStyle(editor).opacity)];
        }""")
        editor = first.locator("#groupEditor")
        field = editor.get_by_role("textbox", name="分组名称")
        expect(field).to_be_focused()
        expect(editor).to_have_css("opacity", "1")
        self.assertTrue(0 < mid_height < editor.bounding_box()["height"], mid_height)
        self.assertTrue(0 < mid_opacity < 1, mid_opacity)
        expect(manage).to_have_attribute("aria-expanded", "true")
        expect(first.locator(".group-toggle")).to_have_attribute("aria-expanded", "false")

        field.fill("待保存名称")
        field.evaluate("input => input.setSelectionRange(1, 3)")
        data["instances"][0]["name"] = "已刷新"
        page.evaluate("SSH.loadInstances()")
        expect(field).to_be_focused()
        expect(field).to_have_value("待保存名称")
        self.assertEqual(field.evaluate("input => [input.selectionStart, input.selectionEnd]"), [1, 3])
        page.emulate_media(reduced_motion="reduce")
        second.locator(".group-manage").click()
        expect(manage).to_have_attribute("aria-expanded", "false")
        expect(second.locator("#groupName")).to_have_value("归档")
        self.assertEqual(second.locator("#groupEditor").evaluate("e => e.getAnimations().length"), 0)
        second.locator("#groupDelete").click()
        expect(second.locator("#groupEditorTitle")).to_have_text("删除「归档」")
        page.keyboard.press("Escape")
        expect(second.locator(".group-manage")).to_be_focused()
        expect(second.locator("#groupEditor")).to_have_css("height", "0px")
        manage.click()
        manage.click()
        expect(manage).to_have_attribute("aria-expanded", "false")
        page.locator("#newGroup").click()
        expect(page.locator("#savedCard > #groupEditor #groupName")).to_be_focused()

    def test_group_editor_survives_unreadable_catalog_and_saves_draft(self):
        page = self.page
        data = self.responses["instances"][1]
        group = {"id": "1" * 32, "name": "训练"}
        data["groups"] = [group]
        page.evaluate("SSH.loadInstances()")
        section = page.locator(f'.instance-group[data-group-id="{group["id"]}"]')
        section.locator(".group-manage").click()
        field = page.locator("#groupName")
        draft = "训练任务草稿"
        field.fill(draft)
        field.evaluate("input => input.setSelectionRange(1, 4, 'backward')")

        outside = page.locator("#savedCard > #groupEditor")
        refreshes = [
            ([], "目录暂不可读", outside),
            ([], "重试仍不可读", outside),
            ([group], "", section.locator("#groupEditor")),
        ]
        for groups, error, editor in refreshes:
            data.update(groups=groups, group_error=error)
            page.evaluate("SSH.loadInstances()")
            expect(editor).to_have_js_property("inert", False)
            expect(field).to_be_focused()
            expect(field).to_have_value(draft)
            self.assertEqual(field.evaluate("input => [input.selectionStart, input.selectionEnd, input.selectionDirection]"),
                             [1, 4, "backward"])

        def rename(route):
            group["name"] = route.request.post_data_json["name"]
            route.fulfill(json=group)

        page.route(f'**/api/ssh/groups/{group["id"]}/rename', rename)
        section.get_by_role("button", name="保存").click()
        expect(section.locator(".group-title")).to_have_text(draft)
        expect(section.locator(".group-manage")).to_be_focused()

    def test_group_editor_closes_when_recovered_catalog_confirms_deletion(self):
        page = self.page
        data = self.responses["instances"][1]
        data["groups"] = [{"id": "1" * 32, "name": "训练"}]
        page.evaluate("SSH.loadInstances()")
        page.get_by_role("button", name="管理分组：训练", exact=True).click()
        data.update(groups=[], group_error="目录暂不可读")
        page.evaluate("SSH.loadInstances()")
        page.locator("#groupDelete").click()
        expect(page.locator("#groupEditorTitle")).to_have_text("删除「训练」")

        data["group_error"] = ""
        page.evaluate("SSH.loadInstances()")
        expect(page.locator("#groupEditor")).to_have_js_property("inert", True)
        expect(page.locator("#listFeedback")).to_contain_text("正在编辑的分组已被删除")
        expect(page.locator("#newGroup")).to_be_focused()

    def test_group_manage_near_scroll_end_and_external_deletion(self):
        page = self.page
        page.set_viewport_size({"width": 1280, "height": 650})
        groups = [{"id": f"{i:032x}", "name": f"项目 {i}"} for i in range(14)]
        self.responses["instances"][1]["groups"] = groups
        page.evaluate("SSH.loadInstances()")
        page.clock.resume()
        page.emulate_media(reduced_motion="no-preference")
        group = groups[-1]
        manage = page.get_by_role("button", name="管理分组：" + group["name"], exact=True)
        manage.scroll_into_view_if_needed()
        distance = manage.evaluate("""button => {
            const before = button.getBoundingClientRect().top;
            button.click();
            return Math.abs(button.getBoundingClientRect().top - before);
        }""")
        self.assertLess(distance, 1)
        expect(page.locator("#groupSubmit")).to_be_in_viewport(ratio=1)
        expect(manage).to_be_in_viewport(ratio=1)
        page.locator("#groupName").fill("尚未保存的名称")
        groups.remove(group)
        page.evaluate("SSH.loadInstances()")
        expect(page.locator("#listFeedback")).to_contain_text("正在编辑的分组已被删除")
        expect(page.locator("#groupEditor")).to_have_css("height", "0px")
        expect(page.locator("#groupName")).to_have_value("")
        expect(page.locator("#newGroup")).to_be_focused()

    def test_group_picker_scroll_keyboard_dismissal_and_collect(self):
        page = self.page
        page.set_viewport_size({"width": 1280, "height": 410})
        data = self.responses["instances"][1]
        groups = [{"id": f"{i:032x}", "name": f"项目 {i}"} for i in range(24)]
        first = data["instances"][0]
        first["group_id"] = groups[0]["id"]
        second = dict(first, terminal_id="b" * 64, name="第二台")
        data.update(groups=groups, instances=[first, second])
        page.evaluate("SSH.loadInstances()")
        source = page.locator(".instance-group").first
        target = page.locator(".instance-group").nth(1)
        expect(source.locator(".folder-front")).to_be_visible()
        expect(target.locator(".group-folder")).to_have_css("fill", "none")
        expect(target.locator(".folder-front")).to_be_hidden()
        target.locator(".group-toggle").click()
        page.locator(".group-move").first.click()
        choice = page.get_by_role("combobox", name="目标分组")
        submit = page.locator("#groupSubmit")
        expect(submit).to_be_disabled()
        choice.press("Enter")
        page.keyboard.press("End")
        last = page.get_by_role("option", name="未分组")
        expect(last).to_be_focused()
        expect(last).to_be_in_viewport(ratio=1)
        box = last.bounding_box()
        self.assertLessEqual(box["y"] + box["height"], choice.bounding_box()["y"])
        page.keyboard.press("Escape")
        expect(choice).to_be_focused()
        expect(choice).to_have_value(groups[0]["id"])
        expect(submit).to_be_disabled()
        choice.click()
        page.locator("#initTitle").click()
        self.assertFalse(choice.evaluate("s => s.matches(':open')"))
        expect(page.locator("#groupEditor")).to_be_visible()

        pending = []
        page.route("**/api/ssh/instances/group", lambda route: pending.append(route))
        choice.click()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(choice).to_have_value(groups[1]["id"])
        with page.expect_request("**/api/ssh/instances/group"):
            submit.click()
        expect(choice).to_be_disabled()
        self.assertEqual(pending[0].request.post_data_json, {"instance_id": first["terminal_id"], "group_id": groups[1]["id"]})
        first["group_id"] = groups[1]["id"]
        pending.pop().fulfill(json={})
        expect(target.locator(".group-toggle")).to_be_focused()
        expect(target.locator(".group-count")).to_have_text("1 个实例")
        expect(target.locator(".folder-front")).to_be_visible()

        ungrouped = page.locator(".instance-group").last
        ungrouped.get_by_role("button", name="移入实例到未分组").click()
        collect = page.get_by_role("combobox", name="选择实例")
        collect.click()
        page.get_by_role("option", name="第二台", exact=False).click()
        with page.expect_request("**/api/ssh/instances/group"):
            submit.click()
        self.assertEqual(pending[0].request.post_data_json, {"instance_id": second["terminal_id"], "group_id": None})
        second["group_id"] = None
        pending.pop().fulfill(json={})
        expect(ungrouped.locator(".instance-head strong")).to_have_text("第二台")
        expect(source.locator(".group-folder")).to_have_css("fill", "none")
        expect(source.locator(".folder-front")).to_be_hidden()
        expect(ungrouped.locator(".folder-front")).to_be_visible()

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
