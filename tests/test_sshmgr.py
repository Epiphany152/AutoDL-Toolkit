"""SSH 管理模块的离线单元测试：不连接服务器，不调用 ssh.exe。

运行：.venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sshmgr import api, codex, config, flows, keys, proc, sshconfig, store, tunnel  # noqa: E402
import app_paths  # noqa: E402
from sshmgr.config import Cancelled, Failure, Reporter  # noqa: E402
from sshmgr.jobs import Job, JobManager  # noqa: E402

PATHS = ("APP_ROOT", "CONFIG_DIR", "LOG_DIR", "TUNNEL_DIR", "INSTANCES_FILE",
         "SSH_CONFIG", "KNOWN_HOSTS", "KEY_PATH", "PUB_KEY_PATH")
# 远程脚本测试假设 POSIX 的 HOME/PATH 语义；Windows 的 WSL 启动器和 Git Bash
# 对 Windows 路径的处理不同，因此只在非 Windows 平台运行，缺少 bash 时跳过而不是报错。
BASH = None if os.name == "nt" else shutil.which("bash")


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


class DefaultConfigTests(unittest.TestCase):
    def test_log_dir_defaults_to_unified_data_directory(self):
        override = __import__("os").environ.get("AUTODL_TOOLKIT_LOG_DIR")
        expected = Path(override) if override else app_paths.LOG_DIR
        self.assertEqual(config.LOG_DIR, expected)


class MetaTests(TempPaths):
    def test_meta_exposes_log_directory(self):
        self.assertEqual(api.meta()["log_dir"], str(config.LOG_DIR))


class ParseTests(unittest.TestCase):
    def test_both_port_positions(self):
        self.assertEqual(store.parse_ssh_command("ssh -p 38960 root@region-42.seetacloud.com"),
                         ("root", "region-42.seetacloud.com", 38960))
        self.assertEqual(store.parse_ssh_command("  ssh root@a.example.com -p 2222 "), ("root", "a.example.com", 2222))
        self.assertEqual(store.parse_ssh_command("ssh root@a.example.com"), ("root", "a.example.com", 22))

    def test_rejects_bad_input(self):
        for text in ("", "hello", "ssh -p 70000 root@host"):
            with self.assertRaises(Failure):
                store.parse_ssh_command(text)
        with self.assertRaises(Failure):
            store.new_instance("-oProxyCommand", "host", 22)
        with self.assertRaises(Failure):
            store.new_instance("root", "-host", 22)

    def test_safe_name_matches_powershell(self):
        instance = store.Instance("AutoDL-region-42.seetacloud.com", "root", "region-42.seetacloud.com", 38960)
        self.assertEqual(store.safe_name(instance), "AutoDL-region-42_seetacloud_com-38960")
        self.assertEqual(store.safe_name(store.Instance("测试", "root", "h", 22)), "__-22")

    def test_clean_line(self):
        self.assertEqual(proc.clean_line("\x1b[32m[OK]\x1b[0m done\r\n"), "[OK] done")
        self.assertEqual(proc.clean_line("10%\r50%\r100%"), "100%")


class StoreTests(TempPaths):
    def test_grouping_legacy_records_preserves_fields_and_reads_in_a_fresh_process(self):
        config.CONFIG_DIR.mkdir(parents=True)
        path = config.INSTANCES_FILE
        record = {"Name": "旧实例", "User": "dev", "Host": "GPU.example", "Port": 2322, "ProxyPort": 7897,
                  "RemoteProxyPort": 17897, "IdentityFileName": "lab", "PublicKey": "fixture-public",
                  "WorkDir": "/work/project", "DisplayOrder": 7, "UpdatedAt": "2026-01-01", "Custom": {"keep": True}}
        for old_format in (record, [record], [None, record]):
            with self.subTest(single=isinstance(old_format, dict)):
                path.write_text(json.dumps(old_format, ensure_ascii=False), encoding="utf-8-sig")
                original = path.read_bytes()
                item, = store.load_instances()
                self.assertIsNone(item.group_key)
                self.assertEqual(path.read_bytes(), original)
                group = store.save_group("项目")
                self.assertEqual(path.read_bytes(), original)
                store.set_instance_group(store.instance_id(item), group["id"])
                env = dict(os.environ, AUTODL_MANAGER_DATA_DIR=str(config.APP_ROOT))
                output = subprocess.check_output([sys.executable, "-X", "utf8", "-c",
                    "import json; from sshmgr.store import load_grouped_instances; items, groups = load_grouped_instances(); "
                    "print(json.dumps([groups.names, groups.members[items[0].group_key]]))"], cwd=ROOT, env=env)
                self.assertEqual(json.loads(output), [{group["id"]: "项目"}, group["id"]])
                marked = path.read_bytes()
                written = json.loads(marked)
                saved = written[-1]
                self.assertEqual(written[:-1], old_format[:-1] if isinstance(old_format, list) else [])
                self.assertRegex(saved.pop("GroupKey"), "^[0-9a-f]{32}$")
                self.assertEqual(saved, record)
                store.delete_group(group["id"])
                self.assertEqual(path.read_bytes(), marked)
                self.assertEqual(store.load_grouped_instances()[1].members, {})

    def test_group_updates_follow_the_record_across_connection_updates(self):
        reporter = Reporter()
        a = store.new_instance("root", "first.example", 2200, "同名")
        b = store.new_instance("root", "second.example", 2200, "同名")
        for item in (a, b):
            store.save_instance(item, reporter)
        group = store.save_group("实验")["id"]
        store.set_instance_group(store.instance_id(a), group)
        store.set_instance_group(store.instance_id(b), group)
        self.assertTrue(store.move_instance(store.instance_id(a), store.instance_id(b), "before", within_group=True))
        # 模拟连接任务保存早于移动分组的快照，并更新地址、名称和远程端口。
        moved = replace(a, name="改名", host="new.example", port=2222)
        store.save_instance(moved, reporter, replace_id=store.instance_id(a))
        store.update_saved_remote_port(replace(moved, remote_proxy_port=18888))
        clone = replace(moved, name="副本", host="clone.example")
        store.save_instance(clone, reporter)
        (saved, other, cloned), groups = store.load_grouped_instances()
        self.assertEqual((groups.members[saved.group_key], saved.display_order, saved.remote_port), (group, 0, 18888))
        self.assertEqual((groups.members[other.group_key], other.display_order, cloned.group_key), (group, 1, None))
        store.remove_instance(saved.host, saved.port, record_id=store.instance_id(saved))
        store.save_instance(replace(saved), reporter)
        self.assertIsNone(store.load_instances()[-1].group_key)
        store.set_instance_group(store.instance_id(other), None)
        _, groups = store.load_grouped_instances()
        self.assertEqual(groups.names, {group: "实验"})
        self.assertEqual(groups.members, {})

    def test_failed_or_concurrent_group_writes_preserve_the_last_committed_state(self):
        from concurrent.futures import ThreadPoolExecutor
        item = store.new_instance("root", "fixture.example", 2222)
        store.save_instance(item, Reporter())
        with ThreadPoolExecutor(max_workers=4) as pool:
            groups = list(pool.map(store.save_group, ["A", "B", "C", "D"]))
        store.set_instance_group(store.instance_id(item), groups[0]["id"])
        before = config.INSTANCES_FILE.read_bytes()
        group_file = config.CONFIG_DIR / "instance-groups.json"
        before_groups = group_file.read_bytes()
        with patch.object(store.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            store.delete_group(groups[0]["id"])
        self.assertEqual(config.INSTANCES_FILE.read_bytes(), before)
        self.assertEqual(group_file.read_bytes(), before_groups)
        items, catalog = store.load_grouped_instances()
        self.assertEqual(set(catalog.names), {g["id"] for g in groups})
        self.assertEqual(catalog.members[items[0].group_key], groups[0]["id"])

    def test_interrupted_first_assignment_can_retry_with_the_same_record_key(self):
        item = store.new_instance("root", "fixture.example", 2233)
        store.save_instance(item, Reporter())
        group = store.save_group("项目")["id"]
        replace_file = os.replace

        def fail_group_write(source, target):
            if target.name == "instance-groups.json":
                raise OSError("disk full")
            return replace_file(source, target)

        with patch.object(store.os, "replace", side_effect=fail_group_write), self.assertRaises(OSError):
            store.set_instance_group(store.instance_id(item), group)
        (marked,), groups = store.load_grouped_instances()
        self.assertIsNotNone(marked.group_key)
        self.assertEqual(replace(marked, group_key=None), item)
        self.assertEqual(groups.members, {})
        before = config.INSTANCES_FILE.read_bytes()
        store.set_instance_group(store.instance_id(item), group)
        self.assertEqual(config.INSTANCES_FILE.read_bytes(), before)
        self.assertEqual(store.load_grouped_instances()[1].members, {marked.group_key: group})

    def test_new_records_with_the_same_label_keep_their_own_account_host_and_port(self):
        reporter = Reporter()
        original = store.new_instance("Lab", "gpu.example", 2201, "训练")
        original.key_name, original.display_order = "original-key", 4
        others = [replace(original, host="other.example"), replace(original, port=2202),
                  replace(original, user="lab")]
        store.save_instance(original, reporter)
        for item in others:
            store.save_instance(item, reporter)
        self.assertEqual(store.load_instances(), [original, *others])
        updated = replace(original, host="GPU.EXAMPLE", name="重命名", key_name="new-key", display_order=None)
        store.save_instance(updated, reporter)
        self.assertEqual(store.load_instances(), [replace(updated, display_order=4), *others])

    def test_default_names_distinguish_accounts_and_ports_and_fit_the_card_api(self):
        host = ".".join(["a" * 60] * 4)
        items = [store.new_instance(user, host, port) for user, port in
                 (("Root", 2201), ("Root", 2202), ("root", 2201))]
        self.assertEqual(len({item.name for item in items}), 3)
        for item in items:
            self.assertLessEqual(len(item.name), 100)
            store.save_instance(item, Reporter())
        self.assertEqual(store.load_instances(), items)

    def test_save_replaces_by_address_and_writes_compatible_json(self):
        reporter = Reporter()
        store.save_instance(store.new_instance("root", "a.example.com", 1000, "旧名称"), reporter)
        store.save_instance(store.new_instance("root", "b.example.com", 2000), reporter)
        store.save_instance(store.new_instance("root", "A.EXAMPLE.COM", 1000, "新名称"), reporter)
        raw = config.INSTANCES_FILE.read_text(encoding="utf-8")
        self.assertTrue(raw.isascii())
        records = json.loads(raw)
        self.assertEqual([item["Name"] for item in records], ["新名称", "AutoDL-root@b.example.com:2000"])
        self.assertEqual(set(records[0]), {"Name", "User", "Host", "Port", "ProxyPort", "WorkDir", "UpdatedAt"})
        self.assertEqual(store.remove_instance("b.example.com", 2000).port, 2000)
        self.assertEqual(len(store.load_instances()), 1)

    def test_duplicate_address_is_located_by_name(self):
        first = store.new_instance("root", "b.example.com", 2000, "X")
        second = replace(first, name="Y")
        store._write_instances([first, second])  # 旧版文件可含同一账户地址的多条记录。
        with self.assertRaises(Failure):
            store.save_instance(replace(first, name="Z"), Reporter())
        self.assertEqual(store.load_instances(), [first, second])
        self.assertIsNone(store.remove_instance("b.example.com", 2000, "Gone"))
        self.assertEqual(store.find_instance("b.example.com", 2000, "Y").name, "Y")
        self.assertEqual(store.remove_instance("b.example.com", 2000, "Y").name, "Y")
        self.assertEqual([item.name for item in store.load_instances()], ["X"])

    def test_reads_powershell_file_with_single_object_and_bom(self):
        config.CONFIG_DIR.mkdir(parents=True)
        record = {"Name": "实例", "User": "root", "Host": "h.example.com", "Port": 22, "ProxyPort": 7897,
                  "WorkDir": "/root/autodl-tmp/graduation-design", "UpdatedAt": "2026-01-01T00:00:00"}
        config.INSTANCES_FILE.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8-sig")
        self.assertEqual(store.load_instances()[0].name, "实例")


class SshConfigTests(TempPaths):
    def test_alias_removal_matches_user_exactly_and_host_case_insensitively(self):
        item = store.new_instance("Lab", "GPU.example", 2222)
        sshconfig.update_alias(item, Reporter())
        original = config.SSH_CONFIG.read_bytes()
        other = replace(item, user="lab", host="gpu.example")
        self.assertFalse(sshconfig.points_to(other))
        self.assertFalse(sshconfig.remove_alias_for(other, Reporter()))
        self.assertEqual(config.SSH_CONFIG.read_bytes(), original)
        self.assertTrue(sshconfig.remove_alias_for(replace(item, host="gpu.example"), Reporter()))

    def test_interrupted_write_preserves_original_config_and_cleans_temp(self):
        config.SSH_CONFIG.parent.mkdir(parents=True)
        original = b"Host personal\r\n    # \xff\r\n"
        config.SSH_CONFIG.write_bytes(original)
        with patch.object(sshconfig.os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            sshconfig._write("replacement")
        self.assertEqual(config.SSH_CONFIG.read_bytes(), original)
        self.assertEqual(list(config.SSH_CONFIG.parent.iterdir()), [config.SSH_CONFIG])

    def test_update_keeps_user_content_and_single_block(self):
        config.SSH_CONFIG.parent.mkdir(parents=True)
        config.SSH_CONFIG.write_text("Host mine\n    HostName example.org\n", encoding="utf-8")
        first, second = store.new_instance("root", "a.example.com", 1000), store.new_instance("root", "b.example.com", 2000)
        sshconfig.update_alias(first, Reporter())
        sshconfig.update_alias(second, Reporter())
        text = config.SSH_CONFIG.read_text(encoding="utf-8")
        self.assertIn("Host mine", text)
        self.assertEqual(text.count(sshconfig.START_MARKER), 1)
        self.assertTrue(sshconfig.points_to(second) and not sshconfig.points_to(first))

        self.assertFalse(sshconfig.remove_alias_for(first, Reporter()))  # 指向其他实例，不应删除
        self.assertIn(sshconfig.START_MARKER, config.SSH_CONFIG.read_text(encoding="utf-8"))
        self.assertTrue(sshconfig.remove_alias_for(second, Reporter()))
        text = config.SSH_CONFIG.read_text(encoding="utf-8")
        self.assertNotIn(sshconfig.START_MARKER, text)
        self.assertIn("Host mine", text)


class RemoteScriptTests(unittest.TestCase):
    def test_command_decodes_to_lf_script(self):
        instance = store.Instance(name="Box", user="root", host="connect.example.com", port=23456,
                                  proxy_port=7898, work_dir="/root/project dir")
        command = codex.remote_init_command(instance)
        # 代理按实例配置；旧记录的工作目录只用于显示。
        self.assertIn("AUTODL_PROXY_PORT=7898", command)
        self.assertNotIn("AUTODL_WORK_DIR", command)
        encoded = re.search(r"printf '%s' '([A-Za-z0-9+/=]+)' \| base64 -d \| ", command).group(1)
        script = base64.b64decode(encoded).decode("utf-8")
        self.assertNotIn("\r", script)
        self.assertNotIn("graduation-design", script)
        self.assertNotIn("WORK_DIR", script)
        self.assertTrue(script.startswith("set -euo pipefail") and "REMOTE_INIT_DONE" in script)

    def test_remote_initialization_requires_healthy_proxy(self):
        instance = store.new_instance("root", "connect.example.com", 23456, "test")
        cases = [
            (tunnel.ProxyState.UPSTREAM_HTTP_ERROR, "403", "HTTP 403"),
            (tunnel.ProxyState.SSH_FAILED, None, "SSH"),
            (tunnel.ProxyState.SSH_TIMEOUT, None, "超时"),
            (tunnel.ProxyState.UPSTREAM_REQUEST_FAILED, None, "后续目标请求失败"),
            (tunnel.ProxyState.UNKNOWN, None, "可靠判断"),
        ]
        for state, http_status, expected in cases:
            probe = tunnel.ProxyProbe(state, http_status, "模拟诊断")
            with self.subTest(state=state), \
                    patch.object(codex, "test_remote_proxy", return_value=probe), \
                    patch.object(codex, "stream") as remote_stream:
                with self.assertRaisesRegex(Failure, expected):
                    codex.initialize_remote(instance, Reporter())
                remote_stream.assert_not_called()

    def test_remote_script_has_required_markers(self):
        # 不再与 AutoDL_Manager_v1.1.2 的 here-string 逐字比较（两者已按需分叉），
        # 只校验脚本自身的关键契约，避免同目录缺少旧版文件夹时测试失败。
        script = codex.REMOTE_INIT.read_text(encoding="utf-8").replace("\r\n", "\n")
        for marker in ("set -euo pipefail", "# >>> AUTODL MANAGER PROXY >>>",
                       "# >>> AUTODL MANAGER CODEX PATH >>>", "REMOTE_INIT_DONE",
                       "write_atomically", "timeout 10"):
            self.assertIn(marker, script)

    def test_remote_script_has_download_progress_wrapper(self):
        script = codex.REMOTE_INIT.read_text(encoding="utf-8").replace("\r\n", "\n")
        for marker in ("CODEX_PROGRESS", "codex-progress-bin", "AUTODL_INSTALL_CURL",
                       "trap cleanup EXIT", "command -v curl"):
            self.assertIn(marker, script)
        self.assertNotIn("已等待", script)

    def test_initialize_remote_parses_download_progress(self):
        instance = store.new_instance("root", "connect.example.com", 23456, "test")

        class Capture(Reporter):
            def __init__(self):
                super().__init__()
                self.samples, self.lines = [], []

            def progress(self, done, total, phase="download"):
                self.samples.append((done, total))

            def remote(self, text):
                self.lines.append(text)

        reporter = Capture()

        def fake_stream(args, on_line, reporter, timeout):
            on_line("CODEX_PROGRESS 123 456")
            on_line("[INFO] 安装器阶段信息")
            return 0

        healthy = tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY, "200")
        with patch.object(codex, "test_remote_proxy", return_value=healthy), \
                patch.object(codex, "check_desktop") as desktop, \
                patch.object(codex, "stream", side_effect=fake_stream):
            codex.initialize_remote(instance, reporter)
        desktop.assert_called_once_with(instance, reporter)
        self.assertEqual(reporter.samples, [(123, 456)])
        self.assertEqual(reporter.lines, ["[INFO] 安装器阶段信息"])

    def test_device_login_classifies_proxy_probe_failures_before_connecting(self):
        instance = store.new_instance("root", "connect.example.com", 23456, "test")
        cases = [
            (tunnel.ProxyState.UPSTREAM_HTTP_ERROR, "429", "HTTP 429"),
            (tunnel.ProxyState.SSH_FAILED, None, "SSH"),
            (tunnel.ProxyState.SSH_TIMEOUT, None, "超时"),
            (tunnel.ProxyState.UPSTREAM_REQUEST_FAILED, None, "后续目标请求失败"),
            (tunnel.ProxyState.UNKNOWN, None, "可靠判断"),
        ]
        for state, http_status, expected in cases:
            probe = tunnel.ProxyProbe(state, http_status, "模拟诊断")
            with self.subTest(state=state), \
                    patch.object(codex, "test_remote_proxy", return_value=probe), \
                    patch.object(codex, "paramiko_module") as module:
                with self.assertRaisesRegex(Failure, expected):
                    codex.device_code_login(instance, Reporter())
                module.assert_not_called()

    def test_device_login_healthy_probe_reaches_connection_layer(self):
        instance = store.new_instance("root", "connect.example.com", 23456, "test")
        healthy = tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY, "200")

        class ReachedConnectionLayer(Exception):
            pass

        with patch.object(codex, "test_remote_proxy", return_value=healthy), \
                patch.object(codex, "paramiko_module", side_effect=ReachedConnectionLayer):
            with self.assertRaises(ReachedConnectionLayer):
                codex.device_code_login(instance, Reporter())


def answer_when_asked(job, value):
    def run():
        while not job.prompt:
            time.sleep(0.01)
        job.answer(job.prompt["id"], value)
    threading.Thread(target=run, daemon=True).start()


class LocalProxyHealthTests(unittest.TestCase):
    def test_non_200_chatgpt_response_is_not_treated_as_healthy(self):
        with patch.object(tunnel, "require_tools", return_value={"curl": "curl"}), \
             patch.object(tunnel, "run", return_value=(0, "403", "")):
            with self.assertRaises(Failure):
                tunnel.test_local_clash(Reporter())

    def test_http_200_chatgpt_response_passes(self):
        reporter = Reporter()
        with patch.object(tunnel, "require_tools", return_value={"curl": "curl"}), \
             patch.object(tunnel, "run", return_value=(0, "200", "")):
            tunnel.test_local_clash(reporter)
        self.assertIn("HTTP 状态码：200", reporter.messages[-1]["text"])

    def test_custom_port_is_used(self):
        with patch.object(tunnel, "require_tools", return_value={"curl": "curl"}), \
             patch.object(tunnel, "run", return_value=(0, "200", "")) as run:
            tunnel.test_local_clash(Reporter(), 7898)
        self.assertIn("http://127.0.0.1:7898", run.call_args.args[0])


@unittest.skipUnless(BASH, "远程脚本测试需要 POSIX bash（Linux/macOS）")
class RemoteProxyConfigTests(unittest.TestCase):
    def _run_remote_init(self, port_open, symlink=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        (home / ".local" / "bin").mkdir(parents=True)
        fake_codex = home / ".local" / "bin" / "codex"
        fake_codex.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "--version" ]; then echo "codex-cli test"; '
            'printf "HTTP_PROXY=%s\\n" "${HTTP_PROXY-UNSET}"; fi\n',
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)

        # Older releases wrote these unmarked exports. The migration must remove
        # only these exact values and retain unrelated shell settings.
        if symlink:
            target = home / "dotfiles" / "bashrc"
            target.parent.mkdir()
            target.write_text("export KEEP=1\n", encoding="utf-8")
            try:
                os.symlink(target, home / ".bashrc")
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"当前环境无法创建符号链接：{error}")
        else:
            (home / ".bashrc").write_text(
                'export HTTP_PROXY="http://127.0.0.1:7897"\n'
                "export https_proxy='http://127.0.0.1:7897'\n"
                'export NO_PROXY="localhost,127.0.0.1,::1"\n'
                'export ALL_PROXY="socks5://keep-this-setting:1080"\n',
                encoding="utf-8",
            )
        (home / ".profile").write_text(
            'export HTTPS_PROXY="http://127.0.0.1:7897"\n'
            'export HTTPS_PROXY="http://custom-proxy.example:8080"\n',
            encoding="utf-8",
        )
        for name in (".bashrc.new", ".profile.new"):
            (home / name).write_bytes(b"user-owned")

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        if port_open:
            probe.listen(socket.SOMAXCONN)
        else:
            probe.close()

        system_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        env = {
            "HOME": str(home),
            "PATH": system_path,
            "AUTODL_PROXY_PORT": str(port),
            "AUTODL_WORK_DIR": str(home / "work"),
        }
        result = subprocess.run(
            [BASH, str(ROOT / "remote_init.sh")], env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Re-running initialization must replace the managed blocks, not append duplicates.
        second = subprocess.run(
            [BASH, str(ROOT / "remote_init.sh")], env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)

        shell = subprocess.run(
            [BASH, "-ic", 'printf "%s\n" "${HTTP_PROXY-UNSET}"; command -v codex'],
            env={"HOME": str(home), "PATH": system_path},
            capture_output=True, text=True, timeout=10,
        )
        if port_open:
            probe.close()
        return home, port, result, shell

    @staticmethod
    def _outside_proxy_block(text):
        lines, inside = [], False
        for line in text.splitlines():
            if line == "# >>> AUTODL MANAGER PROXY >>>":
                inside = True
                continue
            if line == "# <<< AUTODL MANAGER PROXY <<<":
                inside = False
                continue
            if not inside:
                lines.append(line)
        return "\n".join(lines)

    def test_legacy_exports_are_migrated_and_codex_path_preserved(self):
        home, port, result, shell = self._run_remote_init(port_open=False)
        for name in (".bashrc.new", ".profile.new"):
            self.assertEqual((home / name).read_bytes(), b"user-owned")
        bashrc = (home / ".bashrc").read_text(encoding="utf-8")
        profile = (home / ".profile").read_text(encoding="utf-8")
        for content in (self._outside_proxy_block(bashrc), self._outside_proxy_block(profile)):
            self.assertNotIn('export HTTP_PROXY="http://127.0.0.1:7897"', content)
            self.assertNotIn("export https_proxy='http://127.0.0.1:7897'", content)
            self.assertNotIn('export HTTPS_PROXY="http://127.0.0.1:7897"', content)
        self.assertIn('export ALL_PROXY="socks5://keep-this-setting:1080"', bashrc)
        self.assertIn('export HTTPS_PROXY="http://custom-proxy.example:8080"', self._outside_proxy_block(profile))
        self.assertEqual(bashrc.count("# >>> AUTODL MANAGER PROXY >>>"), 1)
        self.assertEqual(bashrc.count("# >>> AUTODL MANAGER CODEX PATH >>>"), 1)
        self.assertEqual(profile.count("# >>> AUTODL MANAGER PROXY >>>"), 1)
        self.assertEqual(profile.count("# >>> AUTODL MANAGER CODEX PATH >>>"), 1)
        self.assertIn(f"/dev/tcp/127.0.0.1/{port}", bashrc)
        self.assertIn("远程代理端口", result.stdout)
        self.assertIn("HTTP_PROXY=UNSET", result.stdout)
        self.assertIn("UNSET", shell.stdout)
        self.assertIn(str(home / ".local" / "bin" / "codex"), shell.stdout)

    def test_new_shell_enables_proxy_only_when_forward_port_is_open(self):
        home, port, result, shell = self._run_remote_init(port_open=True)
        self.assertIn(f"http://127.0.0.1:{port}", shell.stdout)
        self.assertIn(f"HTTP_PROXY=http://127.0.0.1:{port}", result.stdout)
        self.assertIn(str(home / ".local" / "bin" / "codex"), shell.stdout)

    def test_symlinked_bashrc_stays_a_symlink(self):
        # dotfiles 管理器常把 ~/.bashrc 链接到仓库文件；初始化不能把链接换成普通文件。
        home, _, result, _ = self._run_remote_init(port_open=False, symlink=True)
        self.assertTrue((home / ".bashrc").is_symlink())
        text = (home / "dotfiles" / "bashrc").read_text(encoding="utf-8")
        self.assertIn("export KEEP=1", text)
        self.assertIn("# >>> AUTODL MANAGER PROXY >>>", text)
        self.assertIn("# >>> AUTODL MANAGER CODEX PATH >>>", text)
        self.assertIn("REMOTE_INIT_DONE", result.stdout)

    def _run_symlink_chain(self, depth):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        (home / ".local" / "bin").mkdir(parents=True)
        fake_codex = home / ".local" / "bin" / "codex"
        fake_codex.write_text("#!/bin/bash\necho codex-test\n", encoding="utf-8")
        fake_codex.chmod(0o755)
        target = home / "dotfiles" / "bashrc"
        target.parent.mkdir()
        target.write_text("export KEEP=1\n", encoding="utf-8")
        links = [home / ".bashrc"] + [home / f".bashrc.{index}" for index in range(1, depth)]
        try:
            os.symlink(target, links[-1])
            for index in range(len(links) - 2, -1, -1):
                os.symlink(links[index + 1], links[index])
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"当前环境无法创建符号链接：{error}")
        result = subprocess.run(
            [BASH, str(ROOT / "remote_init.sh")],
            env={"HOME": str(home),
                 "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                 "AUTODL_PROXY_PORT": "7897", "AUTODL_WORK_DIR": str(home / "work")},
            capture_output=True, text=True, timeout=30,
        )
        return links, target, result

    def test_deep_symlink_chain_is_updated_at_the_final_target(self):
        # 六层链接必须一路解析到真实文件，不能把中间某层换成普通文件。
        links, target, result = self._run_symlink_chain(6)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for link in links:
            self.assertTrue(link.is_symlink(), link)
        text = target.read_text(encoding="utf-8")
        self.assertIn("export KEEP=1", text)
        self.assertIn("# >>> AUTODL MANAGER PROXY >>>", text)
        self.assertIn("REMOTE_INIT_DONE", result.stdout)

    def test_symlink_chain_beyond_the_limit_is_refused(self):
        # 超过上限时必须在覆盖前报错退出，不能破坏任何一层链接。
        links, target, result = self._run_symlink_chain(45)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("拒绝覆盖", result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "export KEEP=1\n")
        for link in links:
            self.assertTrue(link.is_symlink(), link)


class TunnelLifecycleTests(TempPaths):
    class FakeProcess:
        started_at = 1700000000.125

        def __init__(self, arguments=None, pid=45678):
            self.arguments = arguments
            self.pid = pid
            self.returncode = None
            self.terminated = False

        def cmdline(self):
            return self.arguments

        def name(self):
            return "ssh.exe"

        def create_time(self):
            return self.started_at

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    def setUp(self):
        super().setUp()
        self.instance = store.new_instance("root", "connect.example.com", 23456, "test")
        self.enterContext(patch("psutil.Process", return_value=self.FakeProcess()))

    def mock_tunnel_processes(self):
        import psutil
        processes = {}

        def launch(arguments, paths):
            pid = 45678 + len(processes)
            processes[pid] = self.FakeProcess(arguments, pid)
            return processes[pid]

        def lookup(pid):
            if pid not in processes or processes[pid].poll() is not None:
                raise psutil.NoSuchProcess(pid)
            return processes[pid]

        self.enterContext(patch.object(tunnel, "require_tools", return_value={"ssh": "ssh.exe"}))
        self.enterContext(patch.object(tunnel, "_launch", side_effect=launch))
        self.enterContext(patch.object(tunnel.time, "sleep"))
        self.enterContext(patch("psutil.Process", side_effect=lookup))
        return processes

    def mock_launches(self, count):
        processes = self.mock_tunnel_processes()
        probes = [tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE),
                  tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY)]
        self.enterContext(patch.object(tunnel, "test_remote_proxy", side_effect=probes * count))
        self.enterContext(patch.object(tunnel, "remote_port_open", return_value=tunnel.PortProbe(tunnel.PortState.CLOSED)))
        return processes

    def test_generated_ssh_commands_have_only_the_bound_identity_and_requested_forward(self):
        ssh = shutil.which("ssh")
        if not ssh:
            self.skipTest("需要 OpenSSH 的离线配置解析模式")
        item = self.instance
        item.identity_path.parent.mkdir(parents=True)
        item.identity_path.touch()
        processes = self.mock_launches(1)
        tunnel.start_reverse_tunnel(item, Reporter())
        background = processes[45678].arguments
        remote = proc.ssh_command(item, "true", accept_new=False)
        # Model a Host * block without reading or modifying the user's config.
        config.SSH_CONFIG.write_text("Host *\n  IdentityFile unrelated-key\n"
                                     "  LocalForward 18181 localhost:80\n  RemoteForward 18282 localhost:81\n")

        def resolved(args):
            check = subprocess.run([ssh, "-G", *args], capture_output=True, text=True, check=True)
            return check.stdout.splitlines()

        for command, forward in ((remote, False), (background, True)):
            with self.subTest(tunnel=forward):
                options = command[1:]
                self.assertEqual(options[options.index("-F") + 1], "none")
                personal = options.copy()
                personal[personal.index("-F") + 1] = str(config.SSH_CONFIG)
                self.assertIn("identityfile unrelated-key", resolved(personal))
                effective = resolved(options)
                self.assertEqual([s for s in effective if s.startswith("identityfile ") and s != "identityfile none"],
                                 ["identityfile " + str(item.identity_path)])
                self.assertFalse(any(s.startswith("localforward ") for s in effective))
                forwards = [s for s in effective if s.startswith("remoteforward ")]
                self.assertEqual(len(forwards), int(forward))
                if forward:
                    self.assertIn(str(item.remote_port), forwards[0])
                self.assertIn("user " + item.user, effective)
                self.assertIn("port " + str(item.port), effective)
        item.identity_path.unlink()
        self.assertEqual([s for s in resolved(remote[1:]) if s.startswith("identityfile ")], ["identityfile none"])
        self.assertTrue(tunnel.tunnel_status(item)["running"])
        # A custom -F must never make an unrelated SSH process look managed.
        index = background.index("-F")
        background[index + 1] = str(config.SSH_CONFIG)
        self.assertFalse(tunnel.tunnel_status(item)["running"])
        del background[index:index + 2]  # Older Toolkit clients did not send -F.
        self.assertTrue(tunnel.tunnel_status(item)["running"])

    def use_legacy_record(self, instance, processes):
        current = tunnel._paths(instance)["pid"]
        legacy = config.TUNNEL_DIR / (store.safe_name(instance) + ".pid")
        pid, _, *key = current.read_text(encoding="utf-8").splitlines()
        legacy.write_text("\n".join([pid, *key]), encoding="utf-8")
        current.unlink()
        arguments = processes[int(pid)].arguments
        arguments[arguments.index("-E") + 1] = str(config.APP_ROOT / "logs" / f"tunnel-{legacy.stem}.log")
        return legacy

    def test_hostname_case_reuses_and_stops_the_original_tunnel(self):
        processes = self.mock_launches(1)
        original = store.new_instance("Lab", "GPU.Example.Invalid", 2222)
        refreshed = store.new_instance("Lab", "gpu.example.invalid", 2222)
        tunnel.start_reverse_tunnel(original, Reporter())
        self.assertEqual(tunnel._paths(original), tunnel._paths(refreshed))
        self.assertEqual(tunnel.tunnel_status(refreshed), {"running": True, "pid": 45678})
        with patch.object(tunnel, "test_remote_proxy", return_value=tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY)):
            self.assertEqual(tunnel.start_reverse_tunnel(refreshed, Reporter()), "managed")
        self.assertFalse(tunnel.stop_tunnel(replace(refreshed, user="lab"), Reporter()))
        self.assertFalse(processes[45678].terminated)
        self.assertTrue(tunnel.stop_tunnel(refreshed, Reporter()))
        self.assertTrue(processes[45678].terminated)
        self.assertFalse(tunnel.tunnel_status(original)["running"])

    def test_colliding_labels_have_independent_processes_and_logs(self):
        processes = self.mock_launches(2)
        first = store.new_instance("root", "a.example.invalid", 2222, "训练")
        second = store.new_instance("root", "b.example.invalid", 2222, "推理")
        self.assertEqual(store.safe_name(first), store.safe_name(second))
        paths = tunnel._paths(first)
        for other in (second, replace(first, name=second.name), replace(first, proxy_port=7898)):
            self.assertTrue(set(paths.values()).isdisjoint(tunnel._paths(other).values()))
        for item in (first, second):
            self.assertEqual(tunnel.start_reverse_tunnel(item, Reporter()), "managed")
        self.assertEqual(tunnel.tunnel_status(first)["pid"], 45678)
        self.assertEqual(tunnel.tunnel_status(second)["pid"], 45679)
        self.assertTrue(tunnel.stop_tunnel(first, Reporter()))
        self.assertTrue(processes[45678].terminated)
        self.assertFalse(processes[45679].terminated)
        self.assertTrue(tunnel._paths(second)["pid"].exists())
        self.assertEqual(tunnel.list_orphans([second]), [])
        self.assertEqual(tunnel.stop_orphans([], Reporter()), 1)
        self.assertTrue(processes[45679].terminated)

    def test_legacy_collision_allows_new_launch_and_orphan_cleanup_of_only_the_old_owner(self):
        processes = self.mock_launches(2)
        owner = store.new_instance("root", "OLD.example.invalid", 2222, "训练")
        other = store.new_instance("root", "new.example.invalid", 2222, "推理")
        owner.key_name = "previous key"
        config.LOG_DIR = Path(self.temp.name) / "current logs"
        tunnel.start_reverse_tunnel(owner, Reporter())
        legacy = self.use_legacy_record(owner, processes)
        owner.host = owner.host.lower()
        self.assertEqual(tunnel.tunnel_status(owner)["pid"], 45678)
        self.assertFalse(tunnel.stop_tunnel(other, Reporter()))
        self.assertTrue(legacy.exists())
        self.assertEqual(tunnel.start_reverse_tunnel(other, Reporter()), "managed")
        self.assertEqual(tunnel.list_orphans([owner, other]), [])
        self.assertEqual(tunnel.stop_orphans(iter([owner, other]), Reporter()), 0)
        self.assertEqual(tunnel.list_orphans([other]), [{"name": legacy.name, "pid": 45678, "running": True}])
        self.assertEqual(tunnel.stop_orphans([other], Reporter()), 1)
        self.assertTrue(processes[45678].terminated)
        self.assertFalse(processes[45679].terminated)
        self.assertTrue(tunnel.stop_tunnel(other, Reporter()))

    def test_ambiguous_legacy_owner_is_preserved_until_it_can_be_identified(self):
        processes = self.mock_launches(1)
        owner = replace(self.instance, name="训练")
        other = replace(owner, name="推理")
        tunnel.start_reverse_tunnel(owner, Reporter())
        legacy = self.use_legacy_record(owner, processes)
        with patch.object(tunnel, "load_instances", return_value=[owner, other]):
            for item in (owner, other):
                self.assertIsNone(tunnel.tunnel_status(item)["running"])
                self.assertFalse(tunnel.stop_tunnel(item, Reporter()))
            self.assertEqual(tunnel.stop_orphans([owner, other], Reporter()), 0)
        self.assertTrue(legacy.exists())
        self.assertFalse(processes[45678].terminated)
        self.assertTrue(tunnel.stop_tunnel(owner, Reporter()))
        self.assertFalse(legacy.exists())

    def test_stop_reports_incomplete_when_a_verified_legacy_process_survives(self):
        import psutil
        processes = self.mock_launches(1)
        tunnel.start_reverse_tunnel(self.instance, Reporter())
        legacy = config.TUNNEL_DIR / (store.safe_name(self.instance) + ".pid")
        arguments = processes[45678].cmdline().copy()
        arguments[arguments.index("-E") + 1] = str(config.LOG_DIR / f"tunnel-{legacy.stem}.log")
        old = self.FakeProcess(arguments, 45679)
        processes[old.pid] = old
        legacy.write_text(str(old.pid), encoding="ascii")
        with patch.object(old, "terminate", side_effect=psutil.AccessDenied(old.pid)):
            self.assertFalse(tunnel.stop_tunnel(self.instance, Reporter()))
        self.assertTrue(processes[45678].terminated)
        self.assertEqual(tunnel.tunnel_status(self.instance)["pid"], old.pid)
        self.assertTrue(tunnel.stop_tunnel(self.instance, Reporter()))

    def test_orphan_stop_preserves_a_record_whose_endpoint_disagrees_with_the_process(self):
        processes = self.mock_launches(1)
        tunnel.start_reverse_tunnel(self.instance, Reporter())
        proc = processes[45678]
        proc.arguments[-1] = "root@other.example.invalid"
        self.assertEqual(tunnel.stop_orphans([], Reporter()), 0)
        self.assertFalse(proc.terminated)
        self.assertTrue(tunnel._paths(self.instance)["pid"].exists())

    def test_reused_pid_pointing_at_a_sibling_tunnel_never_terminates_it(self):
        processes = self.mock_launches(2)
        first = replace(self.instance, name="训练")
        second = replace(self.instance, name="推理", host="other.example.invalid")
        for item in (first, second):
            tunnel.start_reverse_tunnel(item, Reporter())
        processes[45678].returncode = 0
        tunnel._paths(first)["pid"].write_bytes(tunnel._paths(second)["pid"].read_bytes())
        self.assertFalse(tunnel.stop_tunnel(first, Reporter()))
        self.assertFalse(processes[45679].terminated)
        self.assertEqual(tunnel.tunnel_status(second)["pid"], 45679)

    def test_process_must_match_the_recorded_creation_time_even_with_identical_arguments(self):
        import psutil
        processes = self.mock_launches(1)
        tunnel.start_reverse_tunnel(self.instance, Reporter())
        process = processes[45678]
        pid_file = tunnel._paths(self.instance)["pid"]
        with patch.object(process, "create_time", side_effect=psutil.AccessDenied(process.pid)):
            self.assertIsNone(tunnel.tunnel_status(self.instance)["running"])
            self.assertFalse(tunnel.stop_tunnel(self.instance, Reporter()))
            self.assertEqual(tunnel.stop_orphans([], Reporter()), 0)
            self.assertTrue(pid_file.is_file())
        process.started_at += 60
        self.assertFalse(tunnel.tunnel_status(self.instance)["running"])
        self.assertEqual(tunnel.stop_orphans([], Reporter()), 0)
        self.assertFalse(process.terminated)
        self.assertFalse(pid_file.exists())

    def test_new_tunnel_rolls_back_if_its_creation_time_cannot_be_recorded(self):
        import psutil
        processes = self.mock_launches(1)
        with patch.object(self.FakeProcess, "create_time", side_effect=psutil.AccessDenied(45678)):
            with self.assertRaisesRegex(Failure, "创建时间"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertTrue(processes[45678].terminated)
        self.assertEqual(list(config.TUNNEL_DIR.iterdir()), [])

    def test_failed_tunnel_start_rolls_back_process_and_pid_file(self):
        fake = self.FakeProcess()
        with patch.object(tunnel, "test_remote_proxy",
                         return_value=tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)), \
             patch.object(tunnel, "remote_port_open",
                         return_value=tunnel.PortProbe(tunnel.PortState.CLOSED)), \
             patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
             patch.object(tunnel, "_launch", return_value=fake), \
             patch.object(tunnel.time, "sleep", return_value=None):
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        paths = tunnel._paths(self.instance)
        self.assertTrue(fake.terminated)
        self.assertFalse(paths["pid"].exists())
        self.assertFalse(paths["pid"].with_suffix(".pid.tmp").exists())

    def test_owned_process_requires_matching_target_and_reverse_forward(self):
        paths = self._save_valid_pid()

        class Process(self.FakeProcess):
            def __init__(self, target):
                super().__init__()
                self.target = target

            def cmdline(self):
                return ["ssh.exe", "-N", "-T", "-i", str(config.KEY_PATH), "-E", str(paths["log"]),
                        "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                        "-R", "127.0.0.1:7897:127.0.0.1:7897",
                        "-p", "23456", self.target]

        expected = Process("root@connect.example.com")
        with patch("psutil.Process", return_value=expected):
            self.assertIs(tunnel._owned_process(self.instance), expected)

        unrelated = Process("root@other.example.com")
        with patch("psutil.Process", return_value=unrelated):
            self.assertIsNone(tunnel._owned_process(self.instance))
            self.assertFalse(tunnel.stop_tunnel(self.instance, Reporter()))
            self.assertTrue(paths["pid"].exists())

    def test_stop_tunnel_terminates_only_verified_process(self):
        paths = self._save_valid_pid()
        fake = self.FakeProcess()
        with patch.object(tunnel, "_managed_process", return_value=fake):
            self.assertTrue(tunnel.stop_tunnel(self.instance, Reporter()))
        self.assertTrue(fake.terminated)
        self.assertFalse(paths["pid"].exists())

    def test_failed_rollback_keeps_pid_file_for_safe_retry(self):
        class StuckProcess(self.FakeProcess):
            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("ssh", timeout)

            def kill(self):
                pass

        fake = StuckProcess()
        with patch.object(tunnel, "test_remote_proxy",
                         return_value=tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)), \
             patch.object(tunnel, "remote_port_open",
                         return_value=tunnel.PortProbe(tunnel.PortState.CLOSED)), \
             patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
             patch.object(tunnel, "_launch", return_value=fake), \
             patch.object(tunnel.time, "sleep", return_value=None):
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        paths = tunnel._paths(self.instance)
        self.assertTrue(fake.terminated)
        self.assertTrue(paths["pid"].exists())

    def test_stale_pid_record_is_removed_without_killing_an_unverified_process(self):
        paths = tunnel._paths(self.instance)
        paths["pid"].parent.mkdir(parents=True, exist_ok=True)
        paths["pid"].write_text("not-a-pid", encoding="ascii")
        self.assertFalse(tunnel.stop_tunnel(self.instance, Reporter()))
        self.assertFalse(paths["pid"].exists())

    def _save_valid_pid(self, key=None):
        paths = tunnel._paths(self.instance)
        paths["pid"].parent.mkdir(parents=True, exist_ok=True)
        record = f"45678\n{self.FakeProcess.started_at}"
        if key:
            record += "\n" + key
        paths["pid"].write_text(record, encoding="utf-8")
        return paths

    @staticmethod
    def _proxy_output(http_status=None, curl_code=0, started=True, ended=True,
                      http_connect=None, time_connect="0.010000", time_appconnect=None,
                      metrics=True, curl_version="curl/8.5.0"):
        output = f"AUTODL_PROXY_PROBE_VERSION {curl_version}\n" if curl_version else ""
        output += "AUTODL_PROXY_PROBE_BEGIN\n" if started else ""
        if metrics:
            if http_connect is None:
                http_connect = "200" if http_status not in (None, "000") else "000"
            if time_appconnect is None:
                time_appconnect = "0.100000" if http_status not in (None, "000") else "0.000000"
            output += (f"AUTODL_PROXY_PROBE_METRICS {http_status or '000'} {http_connect} "
                       f"{time_connect} {time_appconnect}\n")
        if ended:
            output += f"AUTODL_PROXY_PROBE_END {curl_code}\n"
        return output

    def _endpoint_unreachable_reply(self):
        return (0, self._proxy_output("000", curl_code=7, http_connect="000",
                                     time_connect="0.000000", time_appconnect="0.000000"),
                "curl: (7) Failed to connect to 127.0.0.1 port 7897 after 0 ms: "
                "Couldn't connect to server")

    def _connect_timeout_reply(self):
        return (0, self._proxy_output("000", curl_code=28, http_connect="000",
                                      time_connect="0.000079", time_appconnect="0.000000",
                                      curl_version="curl 7.81.0"),
                "curl: (28) Proxy CONNECT aborted due to timeout")

    def _assert_remote_reply_preserves_tunnel(self, reply, expected_state, expected_message):
        with patch.object(tunnel, "run_ssh", return_value=reply):
            result = tunnel.test_remote_proxy(self.instance)
        self.assertIs(result.state, expected_state)
        self._save_valid_pid()
        with patch.object(tunnel, "run_ssh", return_value=reply), \
                patch.object(tunnel, "stop_tunnel") as stop, \
                patch.object(tunnel, "remote_port_open") as port_probe, \
                patch.object(tunnel, "_launch") as launch:
            with self.assertRaisesRegex(Failure, expected_message):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertTrue(tunnel._paths(self.instance)["pid"].exists())
        stop.assert_not_called()
        port_probe.assert_not_called()
        launch.assert_not_called()

    def test_remote_proxy_http_200_uses_instance_port(self):
        instance = store.new_instance("root", "a.example.com", 1000)
        instance.proxy_port = 7898
        reply = (0, self._proxy_output("200"), "")
        with patch.object(tunnel, "run_ssh", return_value=reply) as ssh:
            result = tunnel.test_remote_proxy(instance)
        self.assertIs(result.state, tunnel.ProxyState.HEALTHY)
        self.assertEqual(result.http_status, "200")
        self.assertEqual(result.curl_code, 0)
        self.assertEqual(result.http_connect, "200")
        self.assertEqual(result.time_connect, 0.01)
        self.assertEqual(result.time_appconnect, 0.1)
        self.assertEqual(result.curl_version, "curl/8.5.0")
        self.assertIn("%{http_connect}", ssh.call_args.args[1])
        self.assertIn("%{time_appconnect}", ssh.call_args.args[1])
        self.assertIn("--noproxy ''", ssh.call_args.args[1])
        self.assertIn("127.0.0.1:7898", ssh.call_args.args[1])

    def test_remote_proxy_distinguishes_http_403_and_429(self):
        for status in ("403", "429"):
            reply = (0, self._proxy_output(status), "")
            with self.subTest(status=status), patch.object(tunnel, "run_ssh", return_value=reply):
                result = tunnel.test_remote_proxy(self.instance)
            self.assertIs(result.state, tunnel.ProxyState.UPSTREAM_HTTP_ERROR)
            self.assertEqual(result.http_status, status)
            self.assertIn(status, tunnel.proxy_failure_message(result))

    def test_remote_proxy_curl_failure_without_stage_evidence_is_unknown(self):
        reply = (0, self._proxy_output("000", curl_code=56, http_connect="000"),
                 "curl: (56) Proxy CONNECT aborted")
        with patch.object(tunnel, "run_ssh", return_value=reply):
            result = tunnel.test_remote_proxy(self.instance)
        self.assertIs(result.state, tunnel.ProxyState.UNKNOWN)
        self.assertEqual(result.curl_code, 56)
        self.assertEqual(result.http_connect, "000")
        self.assertEqual(result.stderr_summary, "curl: (56) Proxy CONNECT aborted")
        self.assertIn("Proxy CONNECT aborted", result.detail)

    def test_connect_established_then_tls_failure_preserves_original_tunnel(self):
        reply = (0, self._proxy_output("000", curl_code=35, http_connect="200",
                                      time_connect="0.020000", time_appconnect="0.000000"),
                 "curl: (35) TLS handshake with target failed")
        self._assert_remote_reply_preserves_tunnel(
            reply, tunnel.ProxyState.UPSTREAM_REQUEST_FAILED, "后续目标请求失败")

    def test_explicit_connect_503_preserves_original_tunnel(self):
        reply = (0, self._proxy_output("000", curl_code=56, http_connect="503",
                                      time_connect="0.020000", time_appconnect="0.000000"),
                 "curl: (56) Received HTTP code 503 from proxy after CONNECT")
        self._assert_remote_reply_preserves_tunnel(
            reply, tunnel.ProxyState.PROXY_CONNECT_REJECTED, "CONNECT.*503")
        with patch.object(tunnel, "run_ssh", return_value=reply):
            result = tunnel.test_remote_proxy(self.instance)
        self.assertEqual(result.http_connect, "503")
        self.assertIn("503", result.stderr_summary)

    def test_dns_and_indefinite_curl_failures_preserve_original_tunnel(self):
        cases = [
            (6, "Could not resolve host"),
            (35, "TLS failure with no verifiable CONNECT response"),
            (56, "Proxy CONNECT aborted"),
        ]
        for code, error in cases:
            reply = (0, self._proxy_output("000", curl_code=code, http_connect="000",
                                          time_connect="0.010000", time_appconnect="0.000000"),
                     f"curl: ({code}) {error}")
            with self.subTest(code=code):
                self._assert_remote_reply_preserves_tunnel(reply, tunnel.ProxyState.UNKNOWN, "无法可靠判断")

    def test_missing_or_incompatible_curl_metrics_are_unknown_and_never_launch(self):
        for output in (
                self._proxy_output("200", metrics=False),
                self._proxy_output("200", http_connect="%{http_connect}"),
                self._proxy_output("200", time_appconnect="%{time_appconnect}")):
            reply = (0, output, "curl: unknown --write-out variable")
            with self.subTest(output=output):
                self._assert_remote_reply_preserves_tunnel(reply, tunnel.ProxyState.UNKNOWN, "无法可靠判断")

    def test_connect_timeout_reports_only_the_stage_observed_by_curl(self):
        reply = self._connect_timeout_reply()
        generic = self._proxy_output("000", curl_code=28, time_connect="0.000000", curl_version="curl 8.14.1")
        cases = [(reply, "已连到远端代理端口"),
                 ((0, generic.replace("\n", "\r\n"), "curl: (28) Connection timed out after 5014 milliseconds\r\n"),
                  "远端 curl 代理请求超时")]
        for response, message in cases:
            with self.subTest(response=response), patch.object(tunnel, "run_ssh", return_value=response):
                probe = tunnel.test_remote_proxy(self.instance)
                self.assertIs(probe.state, tunnel.ProxyState.PROXY_TIMEOUT)
                self.assertIn(message, tunnel.proxy_failure_message(probe))

    def test_interrupted_or_unordered_timeout_probe_preserves_tunnel(self):
        _, output, error = self._connect_timeout_reply()
        for reply in (
                (255, output, error),
                (0, output.replace("AUTODL_PROXY_PROBE_END 28", ""), error),
                (0, "AUTODL_PROXY_PROBE_END 28\n" + output, error)):
            with self.subTest(reply=reply):
                self._assert_remote_reply_preserves_tunnel(reply, tunnel.ProxyState.UNKNOWN, "无法可靠判断")

    def test_timeout_after_connect_or_tls_preserves_the_upstream_failure(self):
        for connect_status, tls_time in (("200", "0.000000"), ("000", "0.100000")):
            output = self._proxy_output("000", curl_code=28, http_connect=connect_status, time_appconnect=tls_time)
            with self.subTest(connect_status=connect_status, tls_time=tls_time):
                self._assert_remote_reply_preserves_tunnel(
                    (0, output, "curl: (28) Operation timed out"), tunnel.ProxyState.UPSTREAM_REQUEST_FAILED,
                    "后续目标请求失败")

    def test_connect_timeout_then_healthy_reuses_the_proxy(self):
        timeout = self._connect_timeout_reply()
        healthy = (0, self._proxy_output("200"), "")
        with patch.object(tunnel, "run_ssh", side_effect=[timeout, healthy]), \
                patch.object(tunnel.time, "sleep"), patch.object(tunnel, "stop_tunnel") as stop, \
                patch.object(tunnel, "remote_port_open") as port, patch.object(tunnel, "_launch") as launch:
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "external")
        stop.assert_not_called()
        port.assert_not_called()
        launch.assert_not_called()

    def test_connect_timeout_then_refused_and_closed_rebuilds_once(self):
        closed = (0, "AUTODL_PORT_PROBE 1\n", "bash: /dev/tcp/127.0.0.1/7897: Connection refused")
        replies = [self._connect_timeout_reply(), self._endpoint_unreachable_reply(),
                   closed, (0, self._proxy_output("200"), "")]
        with patch.object(tunnel, "run_ssh", side_effect=replies) as ssh, \
                patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
                patch.object(tunnel, "_launch", return_value=self.FakeProcess()) as launch, \
                patch.object(tunnel.time, "sleep"):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
        self.assertIn("/dev/tcp/127.0.0.1/7897", ssh.call_args_list[2].args[1])
        launch.assert_called_once()
        self.assertTrue(tunnel._paths(self.instance)["pid"].is_file())

    def _start_tunnel_before_wifi_switch(self):
        processes = self.mock_tunnel_processes()
        replies = [self._endpoint_unreachable_reply(),
                   (0, "AUTODL_PORT_PROBE 1\n", "bash: /dev/tcp/127.0.0.1/7897: Connection refused"),
                   (0, self._proxy_output("200"), "")]
        with patch.object(tunnel, "run_ssh", side_effect=replies):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
        return processes

    def _stale_listener(self, port_state, alternate_probe, stale_port=7897):
        """Route only remote loopback probes. Any other remote command is unexpected."""
        def run_ssh(instance, command, timeout):
            port_match = re.search(r"/dev/tcp/127\.0\.0\.1/(\d+)", command)
            if port_match:
                port = int(port_match[1])
                state = port_state(port)
                if state is tunnel.PortState.OPEN:
                    return 0, "AUTODL_PORT_PROBE 0\n", ""
                if state is tunnel.PortState.CLOSED:
                    return 0, "AUTODL_PORT_PROBE 1\n", f"bash: /dev/tcp/127.0.0.1/{port}: Connection refused"
                return 255, "", "SSH connection lost during port check"
            proxy = re.search(r"--proxy http://127\.0\.0\.1:(\d+)", command)
            self.assertIsNotNone(proxy, command)
            port = int(proxy[1])
            if port == stale_port:
                return self._connect_timeout_reply()
            return alternate_probe(port)

        return patch.object(tunnel, "run_ssh", side_effect=run_ssh)

    def test_stale_listener_uses_checked_free_port_and_reuses_verified_tunnel(self):
        processes = self._start_tunnel_before_wifi_switch()
        old, = processes.values()
        checked = []
        verified = []

        def port_state(port):
            if port not in checked:
                checked.append(port)
            # The original listener and the first alternative are both occupied.
            return tunnel.PortState.OPEN if port in checked[:2] else tunnel.PortState.CLOSED

        def health_check(port):
            if not verified:
                self.assertEqual(self.instance.remote_port, 7897)
                self.assertFalse(old.terminated)
            self.assertIn(port, checked[2:])
            verified.append(port)
            return 0, self._proxy_output("200"), ""

        with self._stale_listener(port_state, health_check):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
            selected = self.instance.remote_port
            self.assertNotEqual(selected, 7897)
            self.assertEqual(self.instance.proxy_port, 7897)
            self.assertEqual(verified, [selected])
            self.assertEqual(checked[0], 7897)
            self.assertEqual(len(processes), 2)
            new = list(processes.values())[-1]
            forwarding = new.arguments[new.arguments.index("-R") + 1]
            self.assertEqual(forwarding, f"127.0.0.1:{selected}:127.0.0.1:7897")
            saved = store.Instance.from_record(self.instance.to_record())
            self.assertEqual(tunnel.start_reverse_tunnel(saved, Reporter()), "managed")
            self.assertEqual(verified, [selected, selected])
            self.assertEqual(len(processes), 2)
        self.assertEqual(tunnel.tunnel_status(saved)["pid"], new.pid)
        self.assertFalse(old.terminated)
        self.assertEqual([item["pid"] for item in tunnel.list_orphans([saved])], [old.pid])
        self.assertTrue(tunnel.stop_tunnel(saved, Reporter()))
        self.assertTrue(new.terminated)
        self.assertFalse(old.terminated)

    def test_repeated_wifi_switch_recycles_only_verified_closed_ports(self):
        processes = self._start_tunnel_before_wifi_switch()

        def port_state(port):
            # Earlier remote listeners have closed, but their local SSH processes are still alive.
            return tunnel.PortState.OPEN if port == self.instance.remote_port else tunnel.PortState.CLOSED

        for switch in range(8):
            old_port = self.instance.remote_port
            previous = processes[tunnel.tunnel_status(self.instance)["pid"]]
            with self._stale_listener(port_state, lambda p: (0, self._proxy_output("200"), ""), stale_port=old_port):
                self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
            self.assertEqual(self.instance.remote_port, 17897 if switch % 2 == 0 else 7897)
            self.assertFalse(previous.terminated)
            self.assertEqual(sum(not proc.terminated for proc in processes.values()), 2)
            self.assertEqual(tunnel.tunnel_status(self.instance)["pid"], list(processes)[-1])

    def test_fixed_pool_busy_recovers_dynamic_port_after_interrupted_save(self):
        processes = self._start_tunnel_before_wifi_switch()
        saved = replace(self.instance)
        ports = [50003, 50005]
        occupied = {7897, *tunnel.ALTERNATE_REMOTE_PORTS, ports[0]}
        healthy = (0, self._proxy_output("200"), "")
        with patch.object(tunnel.secrets.SystemRandom, "sample", return_value=ports), \
                self._stale_listener(lambda p: tunnel.PortState.OPEN if p in occupied else tunnel.PortState.CLOSED,
                                     lambda p: healthy):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertEqual(self.instance.remote_port, ports[1])
        with patch.object(tunnel.secrets.SystemRandom, "sample", return_value=[51000]), \
                self._stale_listener(lambda p: tunnel.PortState.OPEN, lambda p: healthy):
            tunnel.start_reverse_tunnel(saved, Reporter())
        self.assertEqual(saved.remote_port, ports[1])
        self.assertEqual(len(processes), 2)

    def test_alternate_allocation_preserves_sibling_record_and_process_on_same_host(self):
        processes = self._start_tunnel_before_wifi_switch()
        first, second = list(tunnel.ALTERNATE_REMOTE_PORTS)[:2]
        sibling = replace(self.instance, name="other", remote_proxy_port=first)
        healthy = (0, self._proxy_output("200"), "")
        with patch.object(tunnel, "test_remote_proxy", return_value=tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY)):
            tunnel._launch_and_verify_tunnel(sibling, Reporter())
        store.save_instance(sibling, Reporter())
        pid = tunnel.tunnel_status(sibling)["pid"]
        record = tunnel._paths(sibling)["pid"]
        before = record.read_bytes()
        checked = []

        def port_state(port):
            checked.append(port)
            return tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED

        with self._stale_listener(port_state, lambda p: healthy):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertNotIn(first, checked)
        self.assertEqual(self.instance.remote_port, second)
        self.assertFalse(processes[pid].terminated)
        self.assertEqual(record.read_bytes(), before)

    def test_closed_alternate_with_reused_pid_never_signals_replacement_process(self):
        processes = self._start_tunnel_before_wifi_switch()
        original, = processes.values()
        healthy = lambda p: (0, self._proxy_output("200"), "")
        with self._stale_listener(lambda p: tunnel.PortState.OPEN if p == 7897 else tunnel.PortState.CLOSED, healthy):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        stale = self.instance.remote_port
        # The old PID now belongs to a newer process with identical command-line arguments.
        original.started_at += 30
        with self._stale_listener(lambda p: tunnel.PortState.OPEN if p == stale else tunnel.PortState.CLOSED,
                                  healthy, stale_port=stale):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertFalse(original.terminated)
        self.assertNotEqual(tunnel.tunnel_status(self.instance)["pid"], original.pid)
        self.assertEqual(self.instance.remote_port, 7897)

    def test_bind_race_skips_occupied_port_but_old_log_cannot_trigger_fallback(self):
        processes = self._start_tunnel_before_wifi_switch()
        first, second = list(tunnel.ALTERNATE_REMOTE_PORTS)[:2]
        real_launch = tunnel._launch.side_effect
        occupied = {7897}

        def launch(args, paths):
            port = int(args[args.index("-R") + 1].split(":")[1])
            process = real_launch(args, paths)
            if port == first:
                occupied.add(first)
                process.returncode = 255
                with paths["log"].open("a", encoding="utf8") as log:
                    log.write(f"Error: remote port forwarding failed for listen port {first}\n")
            return process

        with patch.object(tunnel, "_launch", side_effect=launch), \
                self._stale_listener(lambda p: tunnel.PortState.OPEN if p in occupied else tunnel.PortState.CLOSED,
                                     lambda p: (0, self._proxy_output("200"), "")):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertEqual(self.instance.remote_port, second)
        candidate = replace(self.instance, remote_proxy_port=first)
        self.assertFalse(tunnel._paths(candidate)["pid"].exists())
        self.assertFalse(list(processes.values())[0].terminated)

        def unrelated_exit(args, paths):
            process = real_launch(args, paths)
            process.returncode = 255
            paths["stderr"].write_text("connection reset", encoding="utf8")
            return process

        with patch.object(tunnel, "_launch", side_effect=unrelated_exit), \
                self.assertRaisesRegex(Failure, "connection reset") as caught:
            tunnel._launch_and_verify_tunnel(candidate, Reporter())
        self.assertNotIsInstance(caught.exception, tunnel.ForwardBindFailure)

    def test_reconnect_with_unsaved_port_recovers_only_the_verified_alternate(self):
        processes = self._start_tunnel_before_wifi_switch()
        saved_record = self.instance.to_record()

        def initially_free(port):
            return tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED

        healthy = (0, self._proxy_output("200"), "")
        with self._stale_listener(initially_free, lambda port: healthy):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
        selected = self.instance.remote_port
        new = processes[tunnel.tunnel_status(self.instance)["pid"]]
        before = tunnel._paths(self.instance)["pid"].read_bytes()
        health_checks = []
        restored = store.Instance.from_record(saved_record)

        def confirm_health(port):
            self.assertEqual(restored.remote_port, 7897)
            health_checks.append(port)
            return healthy

        with self._stale_listener(lambda port: tunnel.PortState.OPEN, confirm_health):
            self.assertEqual(tunnel.start_reverse_tunnel(restored, Reporter()), "managed")
        self.assertEqual(health_checks, [selected])
        self.assertEqual(restored.remote_port, selected)
        self.assertEqual(tunnel.tunnel_status(restored)["pid"], new.pid)
        self.assertEqual(tunnel._paths(restored)["pid"].read_bytes(), before)
        self.assertEqual(len(processes), 2)

        # The old forward vanishes during a successful health check; the saved PID has been reused.
        def replaced_during_check(port):
            self.assertEqual(port, selected)
            new.started_at += 30
            return healthy

        restored = store.Instance.from_record(saved_record)
        with self._stale_listener(lambda port: tunnel.PortState.OPEN, replaced_during_check):
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(restored, Reporter())
        self.assertEqual(restored.remote_port, 7897)

        # On the next retry the PID already mismatches, so even the health probe must be skipped.
        restored = store.Instance.from_record(saved_record)
        with self._stale_listener(lambda port: tunnel.PortState.OPEN, self.fail):
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(restored, Reporter())
        self.assertEqual(restored.remote_port, 7897)
        self.assertTrue(all(not process.terminated for process in processes.values()))
        self.assertEqual(len(processes), 2)

    def test_return_to_original_wifi_reuses_original_port_after_health_check(self):
        processes = self._start_tunnel_before_wifi_switch()
        original, = processes.values()
        healthy = (0, self._proxy_output("200"), "")
        with self._stale_listener(lambda port: tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED,
                                  lambda port: healthy):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
        previous = self.instance.remote_port
        self.assertNotEqual(previous, 7897)

        def recovered(port):
            self.assertEqual(port, 7897)
            self.assertEqual(self.instance.remote_port, previous)
            return healthy

        with self._stale_listener(lambda port: tunnel.PortState.OPEN, recovered, stale_port=previous):
            self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), "managed")
        self.assertEqual(self.instance.remote_port, 7897)
        self.assertEqual(tunnel.tunnel_status(self.instance)["pid"], original.pid)
        self.assertEqual(len(processes), 2)

    def _existing_alternate_after_wifi_switch(self):
        processes = self._start_tunnel_before_wifi_switch()
        saved = replace(self.instance)
        with self._stale_listener(lambda port: tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED,
                                  lambda port: (0, self._proxy_output("200"), "")):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        return processes, saved, replace(self.instance)

    def test_existing_alternate_with_target_http_error_is_reused_without_new_tunnel(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        record = tunnel._paths(candidate)["pid"]
        before = record.read_bytes()
        for status in ("403", "429", "503"):
            reporter = Reporter()
            restored = replace(saved)
            with self.subTest(status=status), \
                    self._stale_listener(
                        lambda port: tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED,
                        lambda port: (0, self._proxy_output(status), "")), \
                    patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                    patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
                self.assertEqual(tunnel.start_reverse_tunnel(restored, reporter), "managed")
                self.assertEqual(restored.remote_port, candidate.remote_port)
                self.assertIn(status, " ".join(message["text"] for message in reporter.messages))
        self.assertEqual(record.read_bytes(), before)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_existing_alternate_rechecks_incomplete_request_before_reusing(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        first_replies = [
            (0, self._proxy_output("000", curl_code=28, http_connect="200", time_appconnect="0.000000"),
             "curl: (28) request timed out after CONNECT"),
            (0, self._proxy_output("429", ended=False), "incomplete probe"),
        ]
        for first in first_replies:
            restored = replace(saved)
            replies = iter([first, (0, self._proxy_output("200"), "")])
            checked = []

            def probe(port):
                self.assertEqual(port, candidate.remote_port)
                checked.append(port)
                return next(replies)

            with self.subTest(first=first), self._stale_listener(lambda port: tunnel.PortState.OPEN, probe), \
                    patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                    patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
                self.assertEqual(tunnel.start_reverse_tunnel(restored, Reporter()), "managed")
            self.assertEqual(checked, [candidate.remote_port, candidate.remote_port])
            self.assertEqual(restored.remote_port, candidate.remote_port)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_unconfirmed_alternate_request_preserves_process_and_aborts_allocation(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        before = {path: path.read_bytes() for path in config.TUNNEL_DIR.glob("*.pid")}
        replies = [
            (0, self._proxy_output("000", curl_code=35, http_connect="200", time_appconnect="0.000000"), "TLS error"),
            (0, self._proxy_output("000", curl_code=28, http_connect="200"), "timeout after CONNECT"),
            (0, self._proxy_output("000", curl_code=56, http_connect="000"), "Proxy CONNECT aborted"),
            (0, self._proxy_output("429", curl_code=18), "partial HTTP response"),
            (0, self._proxy_output("429", ended=False), "interrupted"),
            (255, "", "SSH connection lost"),
        ]
        for reply in replies:
            restored = replace(saved)
            with self.subTest(reply=reply), \
                    self._stale_listener(
                        lambda port: tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED,
                        lambda port: reply), \
                    patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                    patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
                with self.assertRaises(Failure):
                    tunnel.start_reverse_tunnel(restored, Reporter())
                self.assertEqual(restored.remote_port, saved.remote_port)
        self.assertEqual({path: path.read_bytes() for path in config.TUNNEL_DIR.glob("*.pid")}, before)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_alternate_connect_rejection_keeps_process_without_allocating_another_port(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        reply = (0, self._proxy_output("000", curl_code=56, http_connect="407", time_appconnect="0.000000"),
                 "CONNECT tunnel failed, response 407")
        before = {path: path.read_bytes() for path in config.TUNNEL_DIR.glob("*.pid")}
        with self._stale_listener(
                lambda port: tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED,
                lambda port: reply), \
                patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
            with self.assertRaisesRegex(Failure, "407"):
                tunnel.start_reverse_tunnel(saved, Reporter())
        self.assertEqual({path: path.read_bytes() for path in config.TUNNEL_DIR.glob("*.pid")}, before)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_alternate_pre_connect_timeouts_require_port_recheck_before_new_allocation(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        checked = []
        probes = []

        def port_state(port):
            checked.append(port)
            return tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED

        def probe(port):
            probes.append(port)
            return self._connect_timeout_reply() if port == candidate.remote_port else (0, self._proxy_output("200"), "")

        before = tunnel._paths(candidate)["pid"].read_bytes()
        with self._stale_listener(port_state, probe):
            self.assertEqual(tunnel.start_reverse_tunnel(saved, Reporter()), "managed")
        self.assertNotIn(saved.remote_port, (7897, candidate.remote_port))
        self.assertEqual(probes[:2], [candidate.remote_port] * 2)
        self.assertEqual(checked.count(candidate.remote_port), 2)
        self.assertEqual(tunnel._paths(candidate)["pid"].read_bytes(), before)
        self.assertEqual(len(processes), 3)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_alternate_timeouts_with_unknown_port_preserve_existing_tunnels(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        checks = []

        def port_state(port):
            checks.append(port)
            if port == candidate.remote_port and checks.count(port) > 1:
                return tunnel.PortState.UNKNOWN
            return tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED

        with self._stale_listener(port_state, lambda port: self._connect_timeout_reply()), \
                patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
            with self.assertRaisesRegex(Failure, "未确认 CLOSED"):
                tunnel.start_reverse_tunnel(saved, Reporter())
        self.assertEqual(checks.count(candidate.remote_port), 2)
        self.assertEqual(saved.remote_port, 7897)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_alternate_http_response_cannot_bypass_changed_process_identity(self):
        processes, saved, candidate = self._existing_alternate_after_wifi_switch()
        process = processes[tunnel.tunnel_status(candidate)["pid"]]
        before = tunnel._paths(candidate)["pid"].read_bytes()

        def replaced_during_probe(port):
            self.assertEqual(port, candidate.remote_port)
            process.started_at += 30
            return 0, self._proxy_output("429"), ""

        with self._stale_listener(
                lambda port: tunnel.PortState.OPEN if port in (7897, candidate.remote_port) else tunnel.PortState.CLOSED,
                replaced_during_probe), \
                patch.object(tunnel, "_launch", side_effect=AssertionError("extra tunnel")), \
                patch.object(tunnel, "_stop_instance_record", side_effect=AssertionError("existing tunnel stopped")):
            with self.assertRaisesRegex(Failure, "进程身份"):
                tunnel.start_reverse_tunnel(saved, Reporter())
        self.assertEqual(saved.remote_port, 7897)
        self.assertEqual(tunnel._paths(candidate)["pid"].read_bytes(), before)
        self.assertTrue(all(not process.terminated for process in processes.values()))

    def test_unavailable_alternate_ports_preserve_tunnel_and_record(self):
        processes = self._start_tunnel_before_wifi_switch()
        old, = processes.values()
        pid_file = tunnel._paths(self.instance)["pid"]
        before = pid_file.read_bytes()
        for state in (tunnel.PortState.OPEN, tunnel.PortState.UNKNOWN):
            checked = []

            def port_state(port):
                checked.append(port)
                return tunnel.PortState.OPEN if port == 7897 else state

            with self.subTest(candidate_state=state), self._stale_listener(port_state, self.fail):
                with self.assertRaises(Failure):
                    tunnel.start_reverse_tunnel(self.instance, Reporter())
                self.assertTrue(any(port != 7897 for port in checked))
                if state is tunnel.PortState.OPEN:
                    self.assertEqual(len([port for port in checked if port >= 49152]), tunnel.DYNAMIC_PORT_ATTEMPTS)
                self.assertEqual(pid_file.read_bytes(), before)
                self.assertFalse(old.terminated)
                self.assertEqual(len(processes), 1)
                self.assertEqual(self.instance.remote_port, 7897)

    def test_failed_alternate_health_check_rolls_back_only_new_process(self):
        processes = self._start_tunnel_before_wifi_switch()
        old, = processes.values()
        original_record = tunnel._paths(self.instance)["pid"]
        before = original_record.read_bytes()

        def port_state(port):
            return tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED

        def unavailable(port):
            return 0, self._proxy_output("403"), ""

        with self._stale_listener(port_state, unavailable):
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertEqual(self.instance.remote_port, 7897)
        self.assertEqual(original_record.read_bytes(), before)
        self.assertEqual(list(config.TUNNEL_DIR.glob("*.pid")), [original_record])
        self.assertFalse(old.terminated)
        self.assertGreater(len(processes), 1)
        self.assertTrue(all(p.terminated for p in processes.values() if p is not old))

    def test_cancel_during_alternate_health_check_rolls_back_without_switching(self):
        processes = self._start_tunnel_before_wifi_switch()
        old, = processes.values()
        reporter = Reporter()

        def port_state(port):
            return tunnel.PortState.OPEN if port == 7897 else tunnel.PortState.CLOSED

        def cancel_then_respond(port):
            reporter.cancel_requested = True
            return 0, self._proxy_output("200"), ""

        with self._stale_listener(port_state, cancel_then_respond):
            with self.assertRaises(Cancelled):
                tunnel.start_reverse_tunnel(self.instance, reporter)
        self.assertEqual(self.instance.remote_port, 7897)
        self.assertFalse(old.terminated)
        self.assertTrue(list(processes.values())[-1].terminated)
        self.assertEqual(list(config.TUNNEL_DIR.glob("*.pid")), [tunnel._paths(self.instance)["pid"]])

    def test_asymmetric_forward_rejects_changed_local_destination_even_as_orphan(self):
        processes = self.mock_launches(1)
        instance = replace(self.instance, remote_proxy_port=17897)
        tunnel.start_reverse_tunnel(instance, Reporter())
        process, = processes.values()
        args = process.arguments
        args[args.index("-R") + 1] = "127.0.0.1:17897:127.0.0.1:7898"
        self.assertFalse(tunnel.stop_tunnel(instance, Reporter()))
        self.assertEqual(tunnel.stop_orphans([], Reporter()), 0)
        self.assertFalse(process.terminated)

    def test_connect_timeout_retry_can_be_cancelled(self):
        reporter = Reporter()

        def cancel_during_wait(seconds):
            reporter.cancel_requested = True

        with patch.object(tunnel, "run_ssh", return_value=self._connect_timeout_reply()) as ssh, \
                patch.object(tunnel.time, "sleep", side_effect=cancel_during_wait), \
                patch.object(tunnel, "stop_tunnel") as stop, patch.object(tunnel, "_launch") as launch:
            with self.assertRaises(Cancelled):
                tunnel.start_reverse_tunnel(self.instance, reporter)
        ssh.assert_called_once()
        stop.assert_not_called()
        launch.assert_not_called()

    def test_curl_7_alone_is_not_enough_for_automatic_recovery(self):
        for error in (
                "curl: (7) Failed to connect to example.com port 7897: Couldn't connect to server",
                "curl: (7) TLS handshake failed after connecting to 127.0.0.1 port 7897"):
            reply = (0, self._proxy_output("000", curl_code=7, http_connect="000",
                                          time_appconnect="0.000000"), error)
            with self.subTest(error=error):
                self._assert_remote_reply_preserves_tunnel(reply, tunnel.ProxyState.UNKNOWN, "无法可靠判断")

    def test_remote_proxy_distinguishes_ssh_reset_and_local_timeout(self):
        cases = [
            ((255, "", "client_loop: send disconnect: Connection reset"), tunnel.ProxyState.SSH_FAILED),
            ((124, "", "命令超过 45 秒未结束，已终止。"), tunnel.ProxyState.SSH_TIMEOUT),
            (Failure("无法启动 ssh.exe"), tunnel.ProxyState.SSH_FAILED),
        ]
        for reply, expected in cases:
            options = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}
            with self.subTest(expected=expected), patch.object(tunnel, "run_ssh", **options):
                result = tunnel.test_remote_proxy(self.instance)
            self.assertIs(result.state, expected)
            self.assertTrue(result.detail)

    def test_remote_proxy_started_but_interrupted_is_unknown(self):
        reply = (255, self._proxy_output("403", ended=False), "Connection reset")
        with patch.object(tunnel, "run_ssh", return_value=reply):
            result = tunnel.test_remote_proxy(self.instance)
        self.assertIs(result.state, tunnel.ProxyState.UNKNOWN)
        self.assertNotEqual(result.state, tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)

    def test_remote_proxy_unexecuted_command_is_ssh_failed(self):
        reply = (255, "", "Host key verification failed")
        with patch.object(tunnel, "run_ssh", return_value=reply):
            result = tunnel.test_remote_proxy(self.instance)
        self.assertIs(result.state, tunnel.ProxyState.SSH_FAILED)

    def test_probe_results_reject_implicit_boolean_checks(self):
        healthy = tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY, "200")
        open_port = tunnel.PortProbe(tunnel.PortState.OPEN)
        with self.assertRaises(TypeError):
            bool(healthy)
        with self.assertRaises(TypeError):
            bool(open_port)

    def test_remote_port_open_distinguishes_open_closed_and_unknown(self):
        replies = [
            ((0, "AUTODL_PORT_PROBE 0\n", ""), tunnel.PortState.OPEN),
            ((0, "AUTODL_PORT_PROBE 1\n",
              "bash: line 1: /dev/tcp/127.0.0.1/7897: Connection refused"), tunnel.PortState.CLOSED),
            ((0, "AUTODL_PORT_PROBE 124\n", ""), tunnel.PortState.UNKNOWN),
        ]
        for reply, expected in replies:
            with self.subTest(expected=expected), patch.object(tunnel, "run_ssh", return_value=reply) as ssh:
                result = tunnel.remote_port_open(self.instance)
            self.assertIs(result.state, expected)
            if expected is tunnel.PortState.UNKNOWN:
                self.assertIsNot(result.state, tunnel.PortState.CLOSED)
        self.assertIn("timeout 3 bash -c", ssh.call_args.args[1])
        self.assertIn("7897", ssh.call_args.args[1])
        self.assertNotIn("python3", ssh.call_args.args[1])

    def test_bash_port_probe_closed_without_python3_uses_instance_port(self):
        self.instance.proxy_port = 7898
        reply = (0, "AUTODL_PORT_PROBE 1\n",
                 "bash: line 1: /dev/tcp/127.0.0.1/7898: Connection refused")
        with patch.object(tunnel, "run_ssh", return_value=reply) as ssh:
            result = tunnel.remote_port_open(self.instance)
        command = ssh.call_args.args[1]
        self.assertIs(result.state, tunnel.PortState.CLOSED)
        self.assertIn("LC_ALL=C timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/7898'", command)
        self.assertNotIn("python3", command)
        self.assertNotIn("|| echo CLOSED", command)

    def test_bash_port_probe_open_without_python3(self):
        with patch.object(tunnel, "run_ssh", return_value=(0, "AUTODL_PORT_PROBE 0\n", "")) as ssh:
            result = tunnel.remote_port_open(self.instance)
        self.assertIs(result.state, tunnel.PortState.OPEN)
        self.assertIn("bash -c 'exec 3<>/dev/tcp/127.0.0.1/7897'", ssh.call_args.args[1])
        self.assertNotIn("python3", ssh.call_args.args[1])

    def test_remote_port_ssh_and_execution_failures_are_unknown_not_closed(self):
        replies = [
            Failure("SSH unavailable"),
            (255, "", "Connection reset"),
            (124, "", "命令超时"),
            (0, "AUTODL_PORT_PROBE 127\n", "bash: line 1: timeout: command not found"),
            (0, "AUTODL_PORT_PROBE 127\n", "timeout: failed to run command 'bash': No such file or directory"),
            (0, "AUTODL_PORT_PROBE 1\n", "bash: /dev/tcp/127.0.0.1/7897: Network is unreachable"),
            (0, "AUTODL_PORT_PROBE 1\n", "bash: /dev/tcp/127.0.0.1/7897: Connection timed out"),
            (0, "unrecognized output", ""),
        ]
        for reply in replies:
            options = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}
            with self.subTest(reply=reply), patch.object(tunnel, "run_ssh", **options):
                result = tunnel.remote_port_open(self.instance)
            self.assertIs(result.state, tunnel.PortState.UNKNOWN)
            self.assertIsNot(result.state, tunnel.PortState.CLOSED)

    def test_remote_port_probe_only_treats_target_connection_refusal_as_closed(self):
        cases = [
            ("bash: connect: Connection refused\n"
             "bash: line 1: /dev/tcp/127.0.0.1/7897: Connection refused", tunnel.PortState.CLOSED),
            ("bash: connect: Connection refused", tunnel.PortState.UNKNOWN),
            ("bash: /dev/tcp/127.0.0.1/7898: Connection refused", tunnel.PortState.UNKNOWN),
            ("bash: /dev/tcp/127.0.0.1/7897: Network is unreachable", tunnel.PortState.UNKNOWN),
        ]
        for error, expected in cases:
            reply = (0, "AUTODL_PORT_PROBE 1\n", error)
            with self.subTest(error=error), patch.object(tunnel, "run_ssh", return_value=reply) as ssh:
                result = tunnel.remote_port_open(self.instance)
            self.assertIs(result.state, expected)
        remote_command = ssh.call_args.args[1]
        self.assertIn("timeout 3 bash -c", remote_command)
        self.assertNotIn("python3", remote_command)
        self.assertNotIn("|| echo CLOSED", remote_command)

    def test_occupied_remote_port_blocks_tunnel_start(self):
        open_port = tunnel.PortProbe(tunnel.PortState.OPEN)
        with patch.object(tunnel, "test_remote_proxy",
                          return_value=tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)), \
             patch.object(tunnel, "remote_port_open", return_value=open_port), \
             patch.object(tunnel, "_launch") as launch, \
             patch.object(tunnel.time, "monotonic", side_effect=[0, 0, 31]), \
             patch.object(tunnel.time, "sleep", return_value=None):
            with self.assertRaisesRegex(Failure, "最后一次探测结果不再接受"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        launch.assert_not_called()

    def test_healthy_proxy_reuses_without_stopping_or_launching(self):
        healthy = tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY, "200")
        with patch.object(tunnel, "test_remote_proxy", return_value=healthy), \
             patch.object(tunnel, "stop_tunnel") as stop, \
             patch.object(tunnel, "remote_port_open") as port_probe, \
             patch.object(tunnel, "_launch") as launch:
            for running, source in [(True, "managed"), (False, "external"), (None, "unknown")]:
                with self.subTest(running=running), patch.object(tunnel, "tunnel_status", return_value={"running": running}):
                    self.assertEqual(tunnel.start_reverse_tunnel(self.instance, Reporter()), source)
        stop.assert_not_called()
        port_probe.assert_not_called()
        launch.assert_not_called()

    def test_ssh_failure_timeout_and_unknown_preserve_existing_tunnel_and_pid(self):
        for state in (tunnel.ProxyState.SSH_FAILED, tunnel.ProxyState.SSH_TIMEOUT, tunnel.ProxyState.UNKNOWN):
            with self.subTest(state=state):
                paths = self._save_valid_pid()
                before = paths["pid"].read_bytes()
                probe = tunnel.ProxyProbe(state, detail=f"原始错误：{state.value}")
                with patch.object(tunnel, "test_remote_proxy", return_value=probe), \
                     patch.object(tunnel, "stop_tunnel") as stop, \
                     patch.object(tunnel, "remote_port_open") as port_probe, \
                     patch.object(tunnel, "_launch") as launch:
                    with self.assertRaisesRegex(Failure, state.value):
                        tunnel.start_reverse_tunnel(self.instance, Reporter())
                stop.assert_not_called()
                port_probe.assert_not_called()
                launch.assert_not_called()
                self.assertTrue(paths["pid"].exists())
                self.assertEqual(paths["pid"].read_bytes(), before)

    def test_upstream_http_error_preserves_tunnel_and_aborts_rebuild(self):
        probe = tunnel.ProxyProbe(tunnel.ProxyState.UPSTREAM_HTTP_ERROR, "403", "目标响应已完成")
        with patch.object(tunnel, "test_remote_proxy", return_value=probe), \
             patch.object(tunnel, "stop_tunnel") as stop, \
             patch.object(tunnel, "remote_port_open") as port_probe, \
             patch.object(tunnel, "_launch") as launch:
            with self.assertRaisesRegex(Failure, "HTTP 403"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        stop.assert_not_called()
        port_probe.assert_not_called()
        launch.assert_not_called()

    def test_unknown_remote_port_aborts_without_launch(self):
        failed_proxy = tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)
        unknown_port = tunnel.PortProbe(tunnel.PortState.UNKNOWN, "远程 timeout 不可用")
        with patch.object(tunnel, "test_remote_proxy", return_value=failed_proxy), \
             patch.object(tunnel, "stop_tunnel") as stop, \
             patch.object(tunnel, "remote_port_open", return_value=unknown_port), \
             patch.object(tunnel, "_launch") as launch:
            with self.assertRaisesRegex(Failure, "timeout 不可用"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        stop.assert_not_called()  # 远端 CLOSED 确认之前，不能停止原有隧道。
        launch.assert_not_called()

    def test_endpoint_unreachable_with_open_port_preserves_tunnel_and_pid(self):
        self._save_valid_pid()
        with patch.object(tunnel, "run_ssh", return_value=self._endpoint_unreachable_reply()), \
                patch.object(tunnel, "remote_port_open",
                             return_value=tunnel.PortProbe(tunnel.PortState.OPEN)), \
                patch.object(tunnel.time, "monotonic", side_effect=[0, 0, 31]), \
                patch.object(tunnel, "stop_tunnel") as stop, patch.object(tunnel, "_launch") as launch:
            with self.assertRaisesRegex(Failure, "最后一次探测结果不再接受"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertTrue(tunnel._paths(self.instance)["pid"].exists())
        stop.assert_not_called()
        launch.assert_not_called()

    def test_endpoint_unreachable_port_ssh_failure_preserves_tunnel_and_pid(self):
        for port_reply in ((255, "", "SSH Connection reset"), Failure("SSH 无法启动")):
            self._save_valid_pid()
            with self.subTest(port_reply=port_reply), \
                    patch.object(tunnel, "run_ssh",
                                 side_effect=[self._endpoint_unreachable_reply(), port_reply]), \
                    patch.object(tunnel, "stop_tunnel") as stop, patch.object(tunnel, "_launch") as launch:
                with self.assertRaisesRegex(Failure, "无法可靠判断远程.*端口状态"):
                    tunnel.start_reverse_tunnel(self.instance, Reporter())
            self.assertTrue(tunnel._paths(self.instance)["pid"].exists())
            stop.assert_not_called()
            launch.assert_not_called()

    def test_endpoint_unreachable_and_closed_port_allow_one_safe_recovery(self):
        closed = (0, "AUTODL_PORT_PROBE 1\n",
                  "bash: line 1: /dev/tcp/127.0.0.1/7897: Connection refused")
        healthy = (0, self._proxy_output("200"), "")
        fake = self.FakeProcess()
        with patch.object(tunnel, "run_ssh",
                          side_effect=[self._endpoint_unreachable_reply(), closed, healthy]) as ssh, \
                patch.object(tunnel, "stop_tunnel") as stop, \
                patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
                patch.object(tunnel, "_launch", return_value=fake) as launch, \
                patch.object(tunnel.time, "sleep", return_value=None):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertEqual(ssh.call_count, 3)
        self.assertIn("timeout 3 bash -c", ssh.call_args_list[1].args[1])
        self.assertNotIn("python3", ssh.call_args_list[1].args[1])
        stop.assert_called_once()
        launch.assert_called_once()
        self.assertTrue(tunnel.tunnel_status(self.instance))

    def test_closed_port_returned_after_deadline_never_stops_or_launches(self):
        self._save_valid_pid()
        with patch.object(tunnel, "test_remote_proxy",
                          return_value=tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)), \
                patch.object(tunnel, "remote_port_open",
                             return_value=tunnel.PortProbe(tunnel.PortState.CLOSED)), \
                patch.object(tunnel.time, "monotonic", side_effect=[0, 0, 31]), \
                patch.object(tunnel, "stop_tunnel") as stop, patch.object(tunnel, "_launch") as launch:
            with self.assertRaisesRegex(Failure, "最后一次探测结果不再接受"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertTrue(tunnel._paths(self.instance)["pid"].exists())
        stop.assert_not_called()
        launch.assert_not_called()

    def _assert_single_successful_launch(self, port_states):
        fake = self.FakeProcess()
        proxy_probes = [tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE),
                        tunnel.ProxyProbe(tunnel.ProxyState.HEALTHY, "200")]
        with patch.object(tunnel, "test_remote_proxy", side_effect=proxy_probes), \
             patch.object(tunnel, "remote_port_open", side_effect=port_states), \
             patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
             patch.object(tunnel, "_launch", return_value=fake) as launch, \
             patch.object(tunnel.time, "sleep", return_value=None):
            tunnel.start_reverse_tunnel(self.instance, Reporter())
        launch.assert_called_once()
        self.assertTrue(tunnel._paths(self.instance)["pid"].exists())

    def test_closed_remote_port_allows_one_launch(self):
        self._assert_single_successful_launch([tunnel.PortProbe(tunnel.PortState.CLOSED)])

    def test_open_open_closed_launches_once_after_observed_release(self):
        self._assert_single_successful_launch([
            tunnel.PortProbe(tunnel.PortState.OPEN),
            tunnel.PortProbe(tunnel.PortState.OPEN),
            tunnel.PortProbe(tunnel.PortState.CLOSED),
        ])

    def test_persistent_open_wait_is_bounded_and_does_not_launch(self):
        failed_proxy = tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)
        with patch.object(tunnel, "test_remote_proxy", return_value=failed_proxy), \
             patch.object(tunnel, "remote_port_open",
                          return_value=tunnel.PortProbe(tunnel.PortState.OPEN)) as port_probe, \
             patch.object(tunnel, "_launch") as launch, \
             patch.object(tunnel.time, "monotonic", side_effect=[0, 0, 5, 10, 15, 20, 31]), \
             patch.object(tunnel.time, "sleep", return_value=None) as sleep:
            with self.assertRaisesRegex(Failure, "监听者身份未知"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertEqual(port_probe.call_count, 2)
        sleep.assert_called_once_with(1)
        launch.assert_not_called()

    def test_recovery_never_terminates_an_unverified_other_ssh_process(self):
        self._save_valid_pid()

        class OtherSshProcess:
            pid = 45678
            terminated = False

            def cmdline(self):
                return ["ssh.exe", "-N", "-T", "-R", "127.0.0.1:7897:127.0.0.1:7897",
                        "-p", "23456", "root@other.example.com"]

            def name(self):
                return "ssh.exe"

            def terminate(self):
                self.terminated = True

        other = OtherSshProcess()
        failed_proxy = tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)
        unknown_port = tunnel.PortProbe(tunnel.PortState.UNKNOWN, "未知")
        with patch.object(tunnel, "test_remote_proxy", return_value=failed_proxy), \
             patch.object(tunnel, "remote_port_open", return_value=unknown_port), \
             patch("psutil.Process", return_value=other), \
             patch.object(tunnel, "_launch") as launch:
            with self.assertRaises(Failure):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertFalse(other.terminated)
        launch.assert_not_called()

    def test_tunnel_failure_explains_remote_port_conflict(self):
        conflict = str(tunnel._tunnel_failure(7897, "Error: remote port forwarding failed for listen port 7897"))
        self.assertIn("已被占用", conflict)
        generic = str(tunnel._tunnel_failure(7897, "some other error"))
        self.assertIn("SSH 隧道进程已退出", generic)

    def test_tunnel_ready_timeout_is_bounded(self):
        fake = self.FakeProcess()
        with patch.object(tunnel, "test_remote_proxy",
                         return_value=tunnel.ProxyProbe(tunnel.ProxyState.PROXY_ENDPOINT_UNREACHABLE)), \
             patch.object(tunnel, "remote_port_open",
                         return_value=tunnel.PortProbe(tunnel.PortState.CLOSED)), \
             patch.object(tunnel, "require_tools", return_value={"ssh": "ssh"}), \
             patch.object(tunnel, "_launch", return_value=fake), \
             patch.object(tunnel, "READY_TIMEOUT", 0), \
             patch.object(tunnel.time, "sleep", return_value=None):
            with self.assertRaisesRegex(Failure, "秒内"):
                tunnel.start_reverse_tunnel(self.instance, Reporter())
        self.assertTrue(fake.terminated)

    def test_orphan_process_requires_full_manager_signature(self):
        paths = self._save_valid_pid()
        stem = paths["pid"].stem
        log = config.LOG_DIR / f"tunnel-{stem}.log"

        Process = self.FakeProcess

        def command(key=None, log_path=None, port=None):
            return ["ssh.exe", "-N", "-T", "-i", key or str(config.KEY_PATH),
                    "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                    "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
                    "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=accept-new",
                    "-E", log_path or str(log), "-R", "127.0.0.1:7897:127.0.0.1:7897",
                    "-p", port or str(self.instance.port), self.instance.target]

        with patch("psutil.Process", return_value=Process(command())):
            self.assertIsNotNone(tunnel._orphan_process(paths["pid"]))
            self.assertIsNotNone(tunnel._owned_process(self.instance))
        # 任何一项不是本工具启动时的特征，都不能终止该进程。
        for arguments in (command(key=str(config.KEY_PATH) + ".bak"),
                          command(log_path=str(config.LOG_DIR / "tunnel-other.log")),
                          command(port="2222")):
            with patch("psutil.Process", return_value=Process(arguments)):
                self.assertIsNone(tunnel._orphan_process(paths["pid"]))
                self.assertIsNone(tunnel._owned_process(self.instance))
        for flag, value in (("-R", "127.0.0.1:7898:127.0.0.1:7898"),
                            ("-p", str(self.instance.port) + "0")):
            arguments = command()
            arguments[arguments.index(flag) + 1] = value
            with patch("psutil.Process", return_value=Process(arguments)):
                self.assertIsNone(tunnel._owned_process(self.instance))
        for arguments in (command()[:-1] + [self.instance.target + ".other"],
                          command()[:-1] + ["-i", str(config.KEY_PATH), self.instance.target],
                          command() + ["command"]):
            with patch("psutil.Process", return_value=Process(arguments)):
                self.assertIsNone(tunnel._owned_process(self.instance))
        custom = config.KEY_PATH.parent / "项目 key"
        self._save_valid_pid(custom.name)
        with patch("psutil.Process", return_value=Process(command(key=str(custom)))):
            self.assertIsNotNone(tunnel._orphan_process(paths["pid"]))
            self.assertIsNotNone(tunnel._owned_process(self.instance))
        with patch("psutil.Process", return_value=Process(command())):
            self.assertIsNone(tunnel._orphan_process(paths["pid"]))

    def test_orphans_are_listed_and_stopped(self):
        paths = self._save_valid_pid()
        self.assertEqual(tunnel.list_orphans([self.instance]), [])
        fake = self.FakeProcess()
        with patch.object(tunnel, "_orphan_process", return_value=fake):
            orphans = tunnel.list_orphans([])
            self.assertEqual([(item["name"], item["running"]) for item in orphans],
                             [(paths["pid"].name, True)])
            self.assertEqual(tunnel.stop_orphans([], Reporter()), 1)
        self.assertTrue(fake.terminated)
        self.assertFalse(paths["pid"].exists())

    def test_records_only_cleanup_preserves_live_and_unverifiable_orphans(self):
        import psutil

        live = self._save_valid_pid()["pid"]
        stale = config.TUNNEL_DIR / "expired-2222.pid"
        unknown = config.TUNNEL_DIR / "unknown-2222.pid"
        stale.touch()
        unknown.touch()
        process = self.FakeProcess()

        def inspect(path):
            if path == unknown:
                raise psutil.AccessDenied()
            return process if path == live else None

        reporter = Reporter()
        with patch.object(tunnel, "_orphan_process", side_effect=inspect), \
             patch.object(tunnel, "_terminate_verified_process") as terminate:
            records = {item["name"]: item for item in tunnel.list_orphans([])}
            self.assertTrue(records[unknown.name]["status_unknown"])
            self.assertTrue(records[live.name]["running"])
            self.assertFalse(records[stale.name]["running"])
            self.assertEqual(tunnel.stop_orphans([], reporter, records_only=True), 0)
        terminate.assert_not_called()
        self.assertTrue(live.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(stale.exists())
        self.assertEqual(sorted(message["level"] for message in reporter.messages), ["ok", "warn", "warn"])


class JobTests(TempPaths):
    def test_shutdown_drains_worker_and_refuses_new_work(self):
        manager = JobManager()
        entered, release = threading.Event(), threading.Event()

        def work(job):
            entered.set()
            release.wait(5)
            job.check_cancel()

        job = manager.start("test", "closing", work)
        self.assertTrue(entered.wait(2))
        try:
            manager.shutdown(grace=0)
            self.assertTrue(job.cancel_requested)
            self.assertEqual(job.snapshot()["state"], "interrupted")
            self.assertIn("核对远端配置", config.SESSION_LOG.read())
            with self.assertRaisesRegex(Failure, "关闭"):
                manager.start("test", "late", work)
            manager.open()
            with self.assertRaisesRegex(Failure, "已有任务"):
                manager.start("test", "overlap", work)
        finally:
            release.set()
            manager.shutdown()
        self.assertEqual(job.state, "cancelled")
        self.assertTrue(job.finished_at)
        manager.open()
        self.assertFalse(manager.busy)

    def test_prompts(self):
        job = Job("test", "测试")
        answer_when_asked(job, True)
        self.assertTrue(job.confirm("继续？"))
        answer_when_asked(job, None)
        self.assertIsNone(job.password("密码"))
        self.assertEqual(job.state, "running")
        threading.Timer(0.05, job.cancel).start()
        with self.assertRaises(Cancelled):
            job.confirm("等待取消")

    def test_password_never_logged(self):
        job = Job("test", "测试")
        answer_when_asked(job, "s3cret-value")
        self.assertEqual(job.password("密码"), "s3cret-value")
        job.secret("ABCD-1234")
        self.assertNotIn("s3cret-value", json.dumps(job.snapshot(), ensure_ascii=False))
        log = config.SESSION_LOG.read()
        self.assertNotIn("s3cret-value", log)
        self.assertNotIn("ABCD-1234", log)

    def test_progress_state_is_pollable(self):
        job = Job("init", "初始化")
        self.assertIsNone(job.snapshot()["progress"])
        job.progress(10 * 1024 * 1024, 100 * 1024 * 1024)
        progress = job.snapshot()["progress"]
        self.assertEqual(progress["done"], 10 * 1024 * 1024)
        self.assertEqual(progress["total"], 100 * 1024 * 1024)
        self.assertGreaterEqual(progress["speed"], 0)
        job.progress(100 * 1024 * 1024, 100 * 1024 * 1024)
        self.assertEqual(job.snapshot()["progress"]["done"], 100 * 1024 * 1024)

    def test_manager_reports_failure(self):
        manager = JobManager()

        def boom(job):
            raise Failure("出错了")
        job = manager.start("test", "测试", boom)
        for _ in range(300):  # finished_at 在最后一次写日志之后才设置
            if job.finished_at:
                break
            time.sleep(0.01)
        self.assertEqual((job.state, job.error), ("failed", "出错了"))
        self.assertFalse(manager.busy)


class FlowTests(TempPaths):
    def test_connect_with_a_deleted_record_cannot_save_it_or_switch_the_alias(self):
        item = store.new_instance("root", "gpu.example", 2201, "训练")
        reporter = Reporter()
        store.save_instance(item, reporter)
        with patch.object(flows, "require_tools"), patch.object(flows, "authenticate"), \
                patch.object(flows, "test_local_clash"), patch.object(flows, "start_reverse_tunnel"), \
                patch.object(flows, "initialize_remote"), \
                patch.object(flows, "configure", side_effect=lambda *args: store.remove_instance(item.host, item.port)):
            with self.assertRaisesRegex(Failure, "原实例记录已变更或删除"):
                flows.connect_saved(reporter, item)
        self.assertEqual(store.load_instances(), [])
        self.assertIsNone(sshconfig.alias_target())

    def test_new_and_declined_migration_keep_both_records_and_use_the_selected_key(self):
        original = replace(store.new_instance("root", "gpu.example", 2201, "训练"),
                           key_name="old", work_dir="/old", remote_proxy_port=17897, display_order=2)
        reporter = Reporter()
        with patch.object(flows, "require_tools"), patch.object(flows, "authenticate") as authenticate, \
                patch.object(flows, "default_key", return_value=config.KEY_PATH.parent / "selected"), \
                patch.object(flows, "test_local_clash"), patch.object(flows, "start_reverse_tunnel"), \
                patch.object(flows, "initialize_remote"), patch.object(flows, "configure"), \
                patch.object(reporter, "confirm", return_value=False) as confirm:
            for mode in ("new", "clone"):
                with self.subTest(mode=mode):
                    store._write_instances([original])
                    flows.initialize(reporter, mode, "root", "gpu.example", 2202, "训练")
                    before, added = store.load_instances()
                    self.assertEqual(before, original)
                    self.assertEqual((added.name, added.port, added.key_name, added.work_dir, added.remote_port),
                                     ("训练", 2202, "selected", "", config.PROXY_PORT))
                    self.assertIsNone(authenticate.call_args.args[1])
                    self.assertEqual(confirm.call_count, int(mode == "clone"))

    def test_failed_confirmed_migration_keeps_the_original_record_and_alias(self):
        original = store.new_instance("root", "gpu.example", 2201, "训练")
        reporter = Reporter()
        store.save_instance(original, reporter)
        sshconfig.update_alias(original, reporter)
        with patch.object(flows, "require_tools"), patch.object(flows, "authenticate"), \
                patch.object(reporter, "confirm", return_value=True), patch.object(flows, "test_local_clash"), \
                patch.object(flows, "start_reverse_tunnel", return_value="managed"), \
                patch.object(flows, "initialize_remote", side_effect=Failure("初始化失败")), self.assertRaises(Failure):
            flows.initialize(reporter, "clone", "root", "gpu.example", 2202, "训练")
        self.assertEqual(store.load_instances(), [original])
        self.assertTrue(sshconfig.points_to(original))

    def test_new_instances_bind_default_key_and_old_instances_keep_original_key(self):
        reporter = Reporter()
        legacy = store.new_instance("root", "legacy.example", 22, "旧实例")
        legacy.work_dir = "/root/previous"
        store.save_instance(legacy, reporter)
        with patch.object(flows, "require_tools"), patch.object(flows, "ensure_key_pair", return_value="ssh-ed25519 AAAA"), \
             patch.object(flows, "test_key_auth", return_value=True), \
             patch.object(flows, "complete_setup", side_effect=lambda i, j, a, **kw: store.save_instance(i, j, **kw)), \
             patch.object(reporter, "confirm", return_value=True) as confirm, \
             patch.object(flows, "default_key", return_value=config.KEY_PATH.parent / "selected"):
            flows.initialize(reporter, "new", "root", "new.example", 22, "新实例")
            flows.initialize(reporter, "new", "root", "legacy.example", 22, "")
            self.assertEqual(store.find_instance("legacy.example", 22).name, legacy.name)
            confirm.assert_not_called()
            flows.initialize(reporter, "clone", "root", "moved.example", 23, "旧实例")
        confirm.assert_called_once()
        self.assertIsNone(store.find_instance("legacy.example", 22))
        saved = store.find_instance("new.example", 22)
        self.assertEqual((saved.identity_path.name, saved.work_dir), ("selected", ""))
        args = proc.ssh_args(saved)
        self.assertEqual(args[args.index("-i") + 1], str(saved.identity_path))
        sshconfig.update_alias(saved, reporter)
        self.assertIn(str(saved.identity_path).replace("\\", "/"), config.SSH_CONFIG.read_text(encoding="utf8"))
        old = store.find_instance("moved.example", 23)
        self.assertEqual((old.identity_path, old.work_dir), (config.KEY_PATH, "/root/previous"))

    def test_declined_connect_is_cancelled_not_done(self):
        instance = store.new_instance("root", "a.example.com", 1000)
        job = Job("connect", "连接")
        with patch.object(flows, "require_tools"), \
             patch.object(flows, "ensure_key_pair", return_value="ssh-ed25519 AAAA"), \
             patch.object(flows, "test_key_auth", return_value=False), \
             patch.object(flows, "complete_setup") as setup:
            answer_when_asked(job, False)
            with self.assertRaises(Cancelled):
                flows.connect_saved(job, instance)
        setup.assert_not_called()

    def test_failed_initialization_leaves_no_record_or_alias(self):
        job = Job("new", "初始化")
        with patch.object(flows, "require_tools"), \
             patch.object(flows, "ensure_key_pair", return_value="ssh-ed25519 AAAA"), \
             patch.object(flows, "test_key_auth", return_value=True), \
             patch.object(flows, "complete_setup", side_effect=Failure("初始化失败")):
            with self.assertRaises(Failure):
                flows.initialize(job, "new", "root", "a.example.com", 1000, "")
        self.assertEqual(store.load_instances(), [])
        self.assertFalse(config.SSH_CONFIG.exists())


class InstanceLookupTests(TempPaths):
    def test_name_lookup_is_case_insensitive_for_duplicate_addresses(self):
        other = store.Instance(name="Other", user="root", host="a.example.com", port=1000)
        mine = store.Instance(name="MyBox", user="root", host="a.example.com", port=1000)
        config.CONFIG_DIR.mkdir(parents=True)
        config.INSTANCES_FILE.write_text(
            json.dumps([other.to_record(), mine.to_record()], ensure_ascii=True), encoding="utf-8")
        # 同地址两条记录时，名称匹配必须忽略大小写，否则会命中第一条（Other）。
        self.assertEqual(store.find_instance("a.example.com", 1000, "mybox").name, "MyBox")
        self.assertEqual(store.find_instance("a.example.com", 1000, "MYBOX").name, "MyBox")


class KeyRetryTests(TempPaths):
    def test_host_key_cleanup_retries_only_once(self):
        instance = store.new_instance("root", "h.example.com", 22)

        class Confirming(Reporter):
            def confirm(self, text):
                return True

        changed = (255, "", "REMOTE HOST IDENTIFICATION HAS CHANGED")
        with patch.object(keys, "require_tools", return_value={"ssh-keygen": "ssh-keygen"}), \
             patch.object(keys, "run_ssh", return_value=changed), \
             patch.object(keys, "run", return_value=(0, "", "")) as run:
            with self.assertRaisesRegex(Failure, "仍检测到主机指纹变化"):
                keys.test_key_auth(instance, Confirming())
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
