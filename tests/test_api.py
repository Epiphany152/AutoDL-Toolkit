"""api.py / hub.py 的接口集成测试。

覆盖：请求保护（x-grab-panel / Origin）、任务取消、异常状态码映射、三种删除流程，
以及 hub 的页面与静态资源。直接调用 ASGI 应用，不引入 httpx / TestClient 依赖。
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sshmgr import api, config, flows, sshconfig, store  # noqa: E402
from sshmgr.config import Failure, Reporter  # noqa: E402
from sshmgr.jobs import JOBS  # noqa: E402
import hub  # noqa: E402

PATHS = ("APP_ROOT", "CONFIG_DIR", "LOG_DIR", "TUNNEL_DIR", "INSTANCES_FILE",
         "SSH_CONFIG", "KNOWN_HOSTS", "KEY_PATH", "PUB_KEY_PATH")
LOOP = asyncio.new_event_loop()
PANEL = {"x-grab-panel": "1"}
SAME_ORIGIN = {"x-grab-panel": "1", "origin": "http://127.0.0.1:8765"}


def asgi(method, path, body=None, headers=None, query=""):
    """最小 ASGI 调用：返回 (状态码, 响应头, 响应体)。"""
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
    sent = []
    body_sent = False
    finished = asyncio.Event()

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        # 请求体只交付一次；等响应写完后再报告断开，否则 FileResponse 会误以为客户端提前离开。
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
    return start["status"], response_headers, data


class TempPaths(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(config, name) for name in PATHS}
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        config.APP_ROOT = base / "AutoDLManager"
        config.CONFIG_DIR, config.LOG_DIR = config.APP_ROOT / "config", config.APP_ROOT / "logs"
        config.TUNNEL_DIR, config.INSTANCES_FILE = config.APP_ROOT / "tunnels", config.APP_ROOT / "config" / "instances.json"
        config.SSH_CONFIG, config.KNOWN_HOSTS = base / ".ssh" / "config", base / ".ssh" / "known_hosts"
        config.KEY_PATH, config.PUB_KEY_PATH = base / ".ssh" / "key", base / ".ssh" / "key.pub"

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(config, name, value)
        self.temp.cleanup()


class ApiTests(TempPaths):
    def setUp(self):
        super().setUp()
        JOBS.current = None
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        config.TUNNEL_DIR.mkdir(parents=True, exist_ok=True)
        config.SSH_CONFIG.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        job = JOBS.current
        if job is not None and not job.finished_at:
            job.cancel()
            for _ in range(300):
                if job.finished_at:
                    break
                time.sleep(0.01)
        JOBS.current = None
        super().tearDown()

    def request(self, method, path, body=None, headers=None, query=""):
        status, response_headers, data = asgi(method, path, body, headers, query)
        parsed = json.loads(data) if data and "json" in response_headers.get("content-type", "") else None
        return status, response_headers, parsed

    def raw(self, method, path):
        return asgi(method, path)

    def seed(self, name="Box", host="a.example.com", port=1000):
        instance = store.new_instance("root", host, port, name)
        store.save_instance(instance, Reporter())
        return instance

    def delete(self, instance, mode):
        return self.request("POST", "/api/ssh/instances/delete",
                            {"host": instance.host, "port": instance.port,
                             "name": instance.name, "mode": mode}, PANEL)

    @staticmethod
    def texts(payload):
        return "\n".join(item["text"] for item in payload["messages"])

    # ---- 请求保护 ----

    def test_post_without_panel_header_is_rejected(self):
        status, _, _ = self.request("POST", "/api/ssh/jobs/init",
                                    {"mode": "new", "command": "ssh root@a.example.com", "name": ""})
        self.assertEqual(status, 403)

    def test_keys_select_and_generate_only_expose_names(self):
        folder = config.KEY_PATH.parent
        name = "我的 SSH key"
        marker = b"-----BEGIN OPENSSH PRIVATE KEY-----\nfixture-private-material\n"
        (folder / name).write_bytes(marker)
        (folder / "known_hosts").write_text("ordinary SSH data")
        (folder / "test.pub").write_text("ssh-ed25519 AAAA")
        path = "/api/ssh/keys"
        listing = self.request("GET", path)[2]
        self.assertEqual(listing["keys"], [name])
        self.assertNotIn("fixture-private-material", str(listing))
        self.assertEqual(self.request("POST", path + "/generate", {})[0], 403)
        for invalid in ("../outside", "C:/private", "test.pub", "known_hosts"):
            self.assertEqual(self.request("POST", path + "/select", {"name": invalid}, PANEL)[0], 400)
        with patch.object(api.identity, "require_tools", return_value={"ssh-keygen": "keygen"}), \
             patch.object(api.identity, "run", return_value=(1, "", "sensitive diagnostic")):
            status, _, error = self.request("POST", path + "/select", {"name": name}, PANEL)
            self.assertEqual(status, 400)
            self.assertNotIn("sensitive diagnostic", str(error))
        def keygen(args):
            if "-y" in args:
                return 0, "ssh-ed25519 AAAA", ""
            dest = Path(args[args.index("-f") + 1])
            dest.write_bytes(marker)
            dest.with_suffix(".pub").write_text("ssh-ed25519 AAAA")
            return 0, "", ""
        with patch.object(api.identity, "require_tools", return_value={"ssh-keygen": "keygen"}), \
             patch.object(api.identity, "run", side_effect=keygen):
            status, _, data = self.request("POST", path + "/select", {"name": name}, PANEL)
            self.assertEqual((status, data["selected"]), (200, name))
            first = self.request("POST", path + "/generate", {}, PANEL)[2]["selected"]
            second = self.request("POST", path + "/generate", {}, PANEL)[2]["selected"]
            self.assertNotEqual(first, second)
            self.assertEqual(self.request("GET", path)[2]["selected"], second)
            self.assertEqual((folder / name).read_bytes(), marker)
            self.assertNotIn("fixture-private-material", (config.CONFIG_DIR / "ssh-identity.json").read_text())

    def test_instance_order_newest_first_and_relative_moves_persist(self):
        def names():
            rows = self.request("GET", "/api/ssh/instances")[2]["instances"]
            return [row["name"] for row in rows]

        a = self.seed("A", "a.example.com")
        b = self.seed("B", "b.example.com")
        self.seed("C", "c.example.com")
        self.assertEqual(names(), ["C", "B", "A"])
        path = "/api/ssh/instances/move"
        move = {"instance_id": store.instance_id(a), "anchor_id": store.instance_id(b), "placement": "before"}
        self.assertEqual(self.request("POST", path, move)[0], 403)
        self.assertEqual(self.request("POST", path, move, PANEL)[0], 200)
        self.assertEqual(names(), ["C", "A", "B"])
        self.seed("D", "d.example.com")
        self.seed("A2", "a.example.com")
        self.assertEqual(names(), ["D", "C", "A2", "B"])
        self.assertEqual(self.request("POST", path, move, PANEL)[0], 409)  # old A is no longer current
        move.update(instance_id=store.instance_id(store.find_instance("c.example.com", 1000)), placement="after")
        self.assertEqual(self.request("POST", path, move, PANEL)[0], 200)
        self.assertEqual(names(), ["D", "A2", "B", "C"])

    def test_group_operations_preserve_instances_and_reject_stale_targets(self):
        a, b = self.seed("A", "a.example.com"), self.seed("B", "b.example.com")
        a_id, b_id = store.instance_id(a), store.instance_id(b)
        groups = "/api/ssh/groups"
        assign = "/api/ssh/instances/group"
        self.assertEqual(self.request("POST", groups, {"name": "毕业设计"})[0], 403)
        for invalid in ("   ", "未分组", "x\ny"):
            self.assertEqual(self.request("POST", groups, {"name": invalid}, PANEL)[0], 400)
        status, _, group = self.request("POST", groups, {"name": "  Project  "}, PANEL)
        self.assertEqual((status, group["name"]), (200, "Project"))
        self.assertEqual(self.request("POST", groups, {"name": "project"}, PANEL)[0], 409)
        second = self.request("POST", groups, {"name": "临时"}, PANEL)[2]
        path = groups + "/" + group["id"]
        self.assertEqual(self.request("POST", path + "/rename", {"name": "临时"}, PANEL)[0], 409)
        self.assertEqual(self.request("POST", path + "/rename", {"name": "毕业设计"}, PANEL)[0], 200)
        for dest in (second["id"], group["id"]):
            self.assertEqual(self.request("POST", assign, {"instance_id": a_id, "group_id": dest}, PANEL)[0], 200)
        self.assertEqual(self.request("POST", assign, {"instance_id": b_id}, PANEL)[0], 422)
        self.assertEqual(self.request("POST", assign, {"instance_id": "0" * 64, "group_id": group["id"]}, PANEL)[0], 409)
        move = {"instance_id": a_id, "anchor_id": b_id, "placement": "before", "within_group": True}
        self.assertEqual(self.request("POST", "/api/ssh/instances/move", move, PANEL)[0], 409)
        listing = self.request("GET", "/api/ssh/instances")[2]
        self.assertEqual([g["name"] for g in listing["groups"]], ["毕业设计", "临时"])
        self.assertEqual([(r["terminal_id"], r["group_id"]) for r in listing["instances"]],
                         [(b_id, None), (a_id, group["id"])])
        self.assertEqual(self.request("POST", path + "/delete", {}, PANEL)[0], 200)
        self.assertEqual(self.request("POST", assign, {"instance_id": b_id, "group_id": group["id"]}, PANEL)[0], 409)
        listing = self.request("GET", "/api/ssh/instances")[2]
        self.assertEqual(listing["groups"], [second])
        self.assertEqual([(r["terminal_id"], r["group_id"]) for r in listing["instances"]], [(b_id, None), (a_id, None)])
        self.assertEqual(self.request("POST", assign, {"instance_id": a_id, "group_id": None}, PANEL)[0], 200)

    def test_terminal_uses_clicked_record_even_with_duplicate_addresses_and_another_alias(self):
        second = self.seed("Second", "b.example.com", 2000)
        store._write_instances([replace(second, name="First"), second])
        sshconfig.update_alias(self.seed("Other", "other.example.com", 3000), Reporter())
        rows = self.request("GET", "/api/ssh/instances")[2]["instances"]
        ids = {row["name"]: row["terminal_id"] for row in rows}
        self.assertEqual(len(set(ids.values())), 3)
        path = "/api/ssh/instances/terminal"
        with patch.object(api.terminal, "open_terminal", side_effect=[True, False]) as launch:
            for body, shell in [({"instance_id": ids["Second"]}, "powershell"),
                                ({"instance_id": ids["Second"], "shell": "cmd"}, "cmd")]:
                status, _, result = self.request("POST", path, body, SAME_ORIGIN)
                self.assertEqual((status, result), (200, {"ok": True, "key_verified": shell == "powershell"}))
                launch.assert_called_with(second, shell)
            store.remove_instance(second.host, second.port, second.name)
            self.assertEqual(self.request("POST", path, {"instance_id": ids["Second"]}, PANEL)[0], 404)
            self.assertEqual(launch.call_count, 2)

    def test_terminal_rejects_invalid_requests_and_reports_launch_failure(self):
        self.seed()
        row = self.request("GET", "/api/ssh/instances")[2]["instances"][0]
        body = {"instance_id": row["terminal_id"]}
        path = "/api/ssh/instances/terminal"
        with patch.object(api.terminal, "open_terminal", side_effect=Failure("无法打开本地终端")) as launch:
            for extra in ({"shell": "bash"}, {"command": "whoami"}, {"key_path": "some.key"},
                          {"host": "other.example"}, {"password": "unused"}):
                self.assertEqual(self.request("POST", path, {**body, **extra}, PANEL)[0], 422)
            self.assertEqual(self.request("POST", path, body)[0], 403)
            self.assertEqual(self.request("POST", path, body, {**PANEL, "origin":"http://example.com"})[0], 403)
            self.assertEqual(self.request("POST", path, {"instance_id": "0" * 64}, PANEL)[0], 404)
            launch.assert_not_called()
            status, _, result = self.request("POST", path, body, PANEL)
            self.assertEqual((status, result["detail"]), (500, "无法打开本地终端"))

    def test_post_with_foreign_origin_is_rejected(self):
        status, _, _ = self.request("POST", "/api/ssh/jobs/init",
                                    {"mode": "new", "command": "ssh root@a.example.com", "name": ""},
                                    {"x-grab-panel": "1", "origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_saved_codex_auth_targets_clicked_instance_and_never_echoes_credentials(self):
        first = self.seed("First")
        self.seed("Other", "other.example.com", 2222)
        target = {"instance_id": api.terminal.instance_id(first)}
        state = {"config": "", "login": "chatgpt", "home": "/home/test/.codex", "keys": []}
        with patch.object(api.codex_auth, "remote", return_value=state) as remote:
            status, _, data = self.request("POST", "/api/ssh/instances/auth/status", target, PANEL)
            self.assertEqual((status, data["mode"]), (200, "chatgpt"))
            self.assertEqual(set(data), {"mode", "label", "base_url"})
            remote.assert_called_once_with(first, "inspect")
        key = "dummy-private-value"
        choice = {"mode": "api_key", "base_url": "https://example.invalid/v1", "api_key": key}
        with patch.object(flows, "change_auth") as change:
            code, _, data = self.request("POST", "/api/ssh/jobs/auth", {**target, "auth": choice}, PANEL)
            self.assertEqual(code, 200)
            for _ in range(100):
                if change.called:
                    break
                time.sleep(0.01)
            self.assertEqual(change.call_args.args[1], first)
            self.assertIs(change.call_args.args[-1], False)
            self.assertNotIn(key, json.dumps(data))
        for path, addr in [("/api/ssh/jobs/auth", target), ("/api/ssh/jobs/init", {"mode":"new","command":"ssh root@test"})]:
            for invalid in ({**choice, "unexpected": key}, {**choice, "base_url": "http://public.invalid"}):
                code, _, data = self.request("POST", path, {**addr, "auth": invalid}, PANEL)
                self.assertIn(code, (400, 422))
                self.assertNotIn(key, json.dumps(data))
        code, _, _ = self.request("POST", "/api/ssh/jobs/auth", {"instance_id":"0"*64,"auth":choice}, PANEL)
        self.assertEqual(code, 404)

    def test_relogin_requires_explicit_chatgpt_request(self):
        instance = self.seed()
        target = {"instance_id": store.instance_id(instance), "reauthenticate": True}
        path = "/api/ssh/jobs/auth"
        with patch.object(flows, "change_auth") as change:
            for invalid in ({"mode": "auto"}, {"mode": "api_key", "base_url": "https://mock.invalid/v1", "api_key": "fixture"}):
                self.assertEqual(self.request("POST", path, {**target, "auth": invalid}, PANEL)[0], 400)
            body = {**target, "auth": {"mode": "chatgpt"}}
            self.assertEqual(self.request("POST", path, {**body, "reauthenticate": "false"}, PANEL)[0], 422)
            self.assertIsNone(JOBS.current)
            self.assertEqual(self.request("POST", path, body, PANEL)[0], 200)
            JOBS._worker.join(5)
            change.assert_called_once_with(JOBS.current, instance, api.AuthChoice(mode="chatgpt"), True)

    def test_post_with_panel_header_and_same_origin_is_allowed(self):
        with patch.object(flows, "initialize", lambda job, *args: job.info("完成")):
            status, _, payload = self.request("POST", "/api/ssh/jobs/init",
                                              {"mode": "new", "command": "ssh root@a.example.com", "name": ""},
                                              SAME_ORIGIN)
        self.assertEqual(status, 200)
        self.assertTrue(payload["job"]["id"])

    # ---- 任务取消与忙碌状态 ----

    def test_cancel_marks_job_cancelled(self):
        def waiting(job, *args):
            job.confirm("等待取消")

        with patch.object(flows, "initialize", waiting):
            status, _, payload = self.request("POST", "/api/ssh/jobs/init",
                                              {"mode": "new", "command": "ssh root@a.example.com", "name": ""},
                                              SAME_ORIGIN)
            self.assertEqual(status, 200)
            job_id = payload["job"]["id"]
            status, _, _ = self.request("POST", "/api/ssh/job/cancel", {"job_id": job_id}, SAME_ORIGIN)
            self.assertEqual(status, 200)
            snapshot = None
            for _ in range(300):
                _, _, payload = self.request("GET", "/api/ssh/job", query=f"job_id={job_id}")
                snapshot = payload["job"]
                if snapshot["state"] == "cancelled":
                    break
                time.sleep(0.01)
        self.assertEqual(snapshot["state"], "cancelled")

    def test_second_job_while_busy_returns_409(self):
        def waiting(job, *args):
            job.confirm("等待")

        with patch.object(flows, "initialize", waiting):
            status, _, payload = self.request("POST", "/api/ssh/jobs/init",
                                              {"mode": "new", "command": "ssh root@a.example.com", "name": ""},
                                              SAME_ORIGIN)
            self.assertEqual(status, 200)
            status, _, _ = self.request("POST", "/api/ssh/jobs/init",
                                        {"mode": "new", "command": "ssh root@b.example.com", "name": ""},
                                        SAME_ORIGIN)
            self.assertEqual(status, 409)
            self.request("POST", "/api/ssh/job/cancel", {"job_id": payload["job"]["id"]}, SAME_ORIGIN)

    # ---- 异常状态码 ----

    def test_unknown_instance_returns_404(self):
        status, _, payload = self.request("POST", "/api/ssh/jobs/connect",
                                          {"host": "nope.example.com", "port": 22}, PANEL)
        self.assertEqual(status, 404)
        self.assertIn("没有找到", payload["detail"])

    def test_connect_reserves_the_record_from_lookup_until_the_worker_finishes(self):
        instance = self.seed()
        target = api.Target(host=instance.host, port=instance.port, name=instance.name)
        read, resume, working, finish = (threading.Event() for _ in range(4))
        lookup = api._instance_or_404

        def pause_after_read(request):
            item = lookup(request)
            read.set()
            self.assertTrue(resume.wait(10))
            return item

        def connect(job, item):
            working.set()
            if finish.wait(10):
                store.save_instance(item, job)

        with patch.object(api, "_instance_or_404", side_effect=pause_after_read) as resolve, \
                patch.object(flows, "connect_saved", side_effect=connect), ThreadPoolExecutor(1) as pool:
            request = pool.submit(api.start_connect, target)
            try:
                self.assertTrue(read.wait(10))
                resolve.side_effect = lookup  # Only the connecting thread pauses.
                self.assertEqual(self.delete(instance, 1)[0], 409)
                resume.set()
                request.result(timeout=10)
                self.assertTrue(working.wait(10))
                self.assertEqual(self.delete(instance, 1)[0], 409)
            finally:
                resume.set()
                finish.set()
                request.result(timeout=10)
                JOBS._worker.join(10)
        self.assertEqual(self.delete(instance, 1)[0], 200)
        self.assertEqual(self.request("POST", "/api/ssh/jobs/connect", target.model_dump(), PANEL)[0], 404)
        self.assertEqual(store.load_instances(), [])

    def test_bad_ssh_command_returns_400(self):
        status, _, _ = self.request("POST", "/api/ssh/jobs/init",
                                    {"mode": "new", "command": "hello", "name": ""}, PANEL)
        self.assertEqual(status, 400)

    def test_damaged_group_file_keeps_connection_cards_available(self):
        instance = self.seed()
        groups = config.CONFIG_DIR / "instance-groups.json"
        groups.write_bytes(b"incomplete")
        status, _, data = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 200)
        self.assertEqual([row["terminal_id"] for row in data["instances"]], [store.instance_id(instance)])
        self.assertIn("无法读取", data["group_error"])
        self.assertEqual(self.request("POST", "/api/ssh/groups", {"name": "新组"}, PANEL)[0], 500)
        self.assertEqual(groups.read_bytes(), b"incomplete")

    def test_store_failure_returns_500(self):
        with patch.object(api, "load_grouped_instances", side_effect=Failure("配置坏了")):
            status, _, payload = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 500)
        self.assertEqual(payload["detail"], "配置坏了")

    def test_oserror_returns_500(self):
        with patch.object(api, "load_grouped_instances", side_effect=OSError("磁盘错误")):
            status, _, payload = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 500)
        self.assertIn("文件或进程操作失败", payload["detail"])

    def test_answer_for_missing_job_returns_409(self):
        status, _, _ = self.request("POST", "/api/ssh/job/answer",
                                    {"job_id": "missing", "prompt_id": "1", "value": True}, PANEL)
        self.assertEqual(status, 409)

    # ---- 删除流程 ----

    def test_delete_mode_1_keeps_alias_and_points_at_orphan_list(self):
        instance = self.seed()
        sshconfig.update_alias(instance, Reporter())
        with patch.object(api, "tunnel_status", return_value={"running": True, "pid": 4242}):
            status, _, payload = self.delete(instance, 1)
        self.assertEqual(status, 200)
        text = self.texts(payload)
        self.assertIn("隧道和 SSH 配置保持不变", text)
        self.assertIn("未关联隧道", text)
        self.assertEqual(store.load_instances(), [])
        self.assertTrue(sshconfig.points_to(instance))

    def test_stop_reports_whether_the_tunnel_was_stopped(self):
        instance = self.seed()
        target = {"name": instance.name, "host": instance.host, "port": instance.port}
        for stopped in (True, False):
            with self.subTest(stopped=stopped), patch.object(api, "stop_tunnel", return_value=stopped):
                code, _, result = self.request("POST", "/api/ssh/tunnel/stop", target, PANEL)
                self.assertEqual(code, 200)
                self.assertIs(result["stopped"], stopped)

    def test_tunnel_actions_require_an_unambiguous_current_instance(self):
        second = self.seed("Second", "b.example.com", 2000)
        first = replace(second, name="First")
        store._write_instances([first, second])
        address = {"host": second.host.upper(), "port": second.port}
        with patch.object(api, "stop_tunnel", return_value=True) as stop:
            for path, extra in (("/api/ssh/tunnel/stop", {}), ("/api/ssh/jobs/connect", {}),
                                ("/api/ssh/instances/delete", {"mode": 2})):
                with self.subTest(path=path):
                    self.assertEqual(self.request("POST", path, {**address, **extra}, PANEL)[0], 409)
                    self.assertEqual(self.request("POST", path, {**address, **extra, "name": "Gone"}, PANEL)[0], 404)
            stop.assert_not_called()
            path = "/api/ssh/tunnel/stop"
            self.assertEqual(self.request("POST", path, {**address, "name": "second"}, PANEL)[0], 200)
            self.assertEqual(stop.call_args.args[0], second)
            store.remove_instance(first.host, first.port, first.name)
            self.assertEqual(self.request("POST", path, {**address, "name": first.name}, PANEL)[0], 404)
            self.assertEqual(self.request("POST", path, address, PANEL)[0], 200)
            self.assertEqual(stop.call_count, 2)

    def test_card_actions_distinguish_accounts_with_the_same_address_and_label(self):
        first = self.seed()
        second = replace(first, user="Root")
        store.save_instance(second, Reporter())
        target = {"host": first.host, "port": first.port, "name": first.name}
        selected = {**target, "instance_id": store.instance_id(second)}
        sshconfig.update_alias(first, Reporter())
        with patch.object(api, "stop_tunnel", return_value=False) as stop:
            self.assertEqual(self.request("POST", "/api/ssh/tunnel/stop", target, PANEL)[0], 409)
            self.assertEqual(self.request("POST", "/api/ssh/tunnel/stop", selected, PANEL)[0], 200)
            self.assertEqual(stop.call_args.args[0], second)
            self.assertEqual(self.request("POST", "/api/ssh/instances/delete", {**selected, "mode": 3}, PANEL)[0], 200)
            self.assertEqual(self.request("POST", "/api/ssh/instances/delete", {**selected, "mode": 1}, PANEL)[0], 404)
            self.assertEqual(self.request("POST", "/api/ssh/jobs/connect", selected, PANEL)[0], 404)
        self.assertEqual(store.load_instances(), [first])
        self.assertTrue(sshconfig.points_to(first))

    def test_delete_mode_2_stops_tunnel_and_keeps_ssh_config(self):
        instance = self.seed()
        sshconfig.update_alias(instance, Reporter())
        with patch.object(api, "stop_tunnel", return_value=True):
            status, _, payload = self.delete(instance, 2)
        self.assertEqual(status, 200)
        text = self.texts(payload)
        self.assertIn("已删除管理器记录并停止隧道", text)
        self.assertIn("SSH 配置保持不变", text)
        self.assertTrue(sshconfig.points_to(instance))

    def test_delete_mode_3_removes_alias_and_reports_it(self):
        instance = self.seed()
        sshconfig.update_alias(instance, Reporter())
        with patch.object(api, "stop_tunnel", return_value=True):
            status, _, payload = self.delete(instance, 3)
        self.assertEqual(status, 200)
        text = self.texts(payload)
        self.assertIn("已移除指向该实例的 autodl-current 别名", text)
        self.assertNotIn("SSH 配置保持不变", text)
        self.assertFalse(sshconfig.points_to(instance))

    def test_delete_mode_3_reports_when_alias_points_elsewhere(self):
        instance = self.seed("Box", "a.example.com", 1000)
        other = self.seed("Other", "b.example.com", 2000)
        sshconfig.update_alias(other, Reporter())
        with patch.object(api, "stop_tunnel", return_value=False):
            status, _, payload = self.delete(instance, 3)
        self.assertEqual(status, 200)
        self.assertIn("未指向该实例", self.texts(payload))
        self.assertTrue(sshconfig.points_to(other))

    # ---- 孤儿隧道 ----

    def test_instances_include_proxy_port_and_orphans(self):
        self.seed()
        orphan = [{"name": "Ghost-22.pid", "pid": None, "running": False}]
        with patch.object(api, "list_orphans", return_value=orphan):
            status, _, payload = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 200)
        self.assertEqual(payload["instances"][0]["proxy_port"], 7897)
        self.assertEqual(payload["instances"][0]["remote_proxy_port"], 7897)
        self.assertEqual(payload["orphans"], orphan)

    def test_recovered_port_survives_later_setup_failure_on_the_matching_record_only(self):
        saved = self.seed()
        sibling = replace(saved, name="Other", remote_proxy_port=27100)
        store._write_instances([sibling, saved])
        attempt = replace(saved, host=saved.host.upper(), work_dir="/unsaved")

        def recover(instance, job):
            instance.remote_proxy_port = 27101
            return "managed"

        def fail_setup(instance, job):
            self.assertEqual(instance.remote_port, 27101)
            raise Failure("simulated initialization failure")

        job = Reporter()
        with patch.object(flows, "test_local_clash") as local_check, \
                patch.object(flows, "start_reverse_tunnel", side_effect=recover), \
                patch.object(flows, "initialize_remote", side_effect=fail_setup):
            # A changed address for the same label still needs a successful initialization.
            for new_instance in (replace(saved, port=2222), replace(saved, user="other"), replace(saved, name="New")):
                with self.subTest(new_instance=new_instance), self.assertRaisesRegex(Failure, "initialization failure"):
                    flows.complete_setup(new_instance, job)
                self.assertEqual(store.load_instances(), [sibling, saved])
            local_check.reset_mock()
            with self.assertRaisesRegex(Failure, "initialization failure"):
                flows.complete_setup(attempt, job)
            local_check.assert_called_once_with(job, saved.proxy_port)
        self.assertEqual(store.load_instances(), [sibling, replace(saved, remote_proxy_port=27101)])
        status, _, payload = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 200)
        row = next(row for row in payload["instances"] if row["name"] == saved.name)
        self.assertEqual((row["proxy_port"], row["remote_proxy_port"]), (7897, 27101))
        self.assertEqual(row["terminal_id"], store.instance_id(saved))

    def test_clone_carries_both_ports_and_legacy_records_keep_their_shape(self):
        saved = self.seed()
        saved.proxy_port = 7898
        self.assertEqual(store.Instance.from_record(saved.to_record()).remote_port, 7898)
        self.assertNotIn("RemoteProxyPort", saved.to_record())
        saved.remote_proxy_port = 27102
        store.save_instance(saved, Reporter())
        reporter = Reporter()
        with patch.object(reporter, "confirm", return_value=True) as confirm, \
                patch.object(flows, "require_tools"), patch.object(flows, "authenticate"), \
                patch.object(flows, "complete_setup") as setup:
            flows.initialize(reporter, "clone", saved.user, saved.host, 2222, saved.name)
        confirm.assert_called_once()
        self.assertEqual(setup.call_args.kwargs["replace_id"], store.instance_id(saved))
        updated = setup.call_args.args[0]
        self.assertEqual((updated.proxy_port, updated.remote_port), (7898, 27102))
        for invalid in (0, 65536):
            with self.subTest(port=invalid), self.assertRaisesRegex(Failure, "远端代理端口"):
                replace(saved, remote_proxy_port=invalid).validate()

    def test_orphan_actions_pass_the_requested_scope(self):
        self.seed()
        for action, records_only in (("clean", True), ("stop", False)):
            with self.subTest(action=action), patch.object(api, "stop_orphans") as stop:
                status, _, _ = self.request("POST", f"/api/ssh/orphans/{action}", {}, PANEL)
                self.assertEqual(status, 200)
                stop.assert_called_once()
                self.assertIs(stop.call_args.kwargs["records_only"], records_only)

    def test_tunnel_cleanup_reserves_the_manager_until_the_pid_records_are_updated(self):
        item = self.seed()
        target = {"name": item.name, "host": item.host, "port": item.port}

        def check_reservation(*args, **kwargs):
            with self.assertRaises(Failure), JOBS.while_idle():
                self.fail("Concurrent SSH work was admitted during tunnel cleanup")
            return True

        for path, function, body in (("/api/ssh/tunnel/stop", "stop_tunnel", target),
                                     ("/api/ssh/orphans/stop", "stop_orphans", {}),
                                     ("/api/ssh/orphans/clean", "stop_orphans", {})):
            with self.subTest(path=path), patch.object(api, function, side_effect=check_reservation) as stop:
                with JOBS.while_idle():
                    self.assertEqual(self.request("POST", path, body, PANEL)[0], 409)
                stop.assert_not_called()
                self.assertEqual(self.request("POST", path, body, PANEL)[0], 200)
                stop.assert_called_once()
                self.assertFalse(JOBS.busy)

    def test_orphans_are_hidden_while_a_job_is_running(self):
        # 初始化会先启动隧道、最后才保存实例，任务进行中不能把它列为孤儿。
        self.seed()

        class Busy:
            busy = True

        with patch.object(api, "JOBS", Busy()), \
             patch.object(api, "list_orphans", return_value=[{"name": "x.pid", "pid": 1, "running": True}]) as scan:
            status, _, payload = self.request("GET", "/api/ssh/instances")
        self.assertEqual(status, 200)
        self.assertEqual(payload["orphans"], [])
        scan.assert_not_called()

    # ---- hub 页面与静态资源 ----

    def test_ssh_page_and_assets_are_served(self):
        status, _, data = self.raw("GET", "/ssh")
        self.assertEqual(status, 200)
        self.assertIn(b"orphanNotice", data)
        status, headers, _ = self.raw("GET", "/hub/hub.css")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-cache")

    def test_grab_page_has_navigation(self):
        status, _, data = self.raw("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'class="hub-nav"', data)
        self.assertIn(b'href="/ssh"', data)


def tearDownModule():
    LOOP.close()


if __name__ == "__main__":
    unittest.main()
