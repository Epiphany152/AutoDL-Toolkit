"""Codex 认证的离线回归测试。所有端点、密钥及远端配置都是测试数据。"""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import tomlkit

from sshmgr import codex, codex_auth as auth, remote_auth
from sshmgr.config import Failure
from sshmgr.store import Instance
from sshmgr.tunnel import ProxyProbe, ProxyState


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.instance = Instance("A", "root", "mock.invalid", 2222)
        self.state = {"home": "/home/test/.codex", "config": '# personal\nmodel = "existing"\n',
                      "digest": "before", "keys": [], "login": "chatgpt",
                      "directory": {"kind": "ids", "ids": ["model-A", "model-B"]}}
        self.api = auth.AuthChoice(mode="api_key", base_url="https://mock.invalid/v1/",
                                   api_key="sample-dummy-key").checked()
        self.job = Mock()

    def apply(self, choice):
        with patch.object(auth, "remote", side_effect=[self.state, {}]) as rpc:
            auth.configure(self.instance, self.job, choice)
        return rpc.call_args.kwargs

    def test_remote_initialization_and_login_use_the_recovered_port(self):
        self.assertNotIn("AUTODL_REQUIRE_PROXY", codex.remote_init_command(self.instance))
        self.instance.remote_proxy_port = 27101
        self.assertIn("AUTODL_REQUIRE_PROXY=1 AUTODL_PROXY_PORT=27101 bash", codex.remote_init_command(self.instance))
        self.job.cancel_requested = False
        with patch.object(codex, "test_remote_proxy", return_value=ProxyProbe(ProxyState.HEALTHY)), \
                patch.object(codex, "paramiko_module"), patch.object(codex, "connect") as connect:
            channel = connect.return_value.get_transport.return_value.open_session.return_value
            channel.recv_ready.return_value = False
            channel.exit_status_ready.return_value = True
            channel.recv_exit_status.return_value = 0
            self.assertTrue(codex.device_code_login(self.instance, self.job))
        command = channel.exec_command.call_args.args[0]
        self.assertIn("/dev/tcp/127.0.0.1/27101", command)
        self.assertIn("HTTPS_PROXY='http://127.0.0.1:27101'", command)
        self.assertNotIn("7897", command)

    def test_multiple_models_rotation_and_restore_chatgpt(self):
        first = self.apply(self.api)
        text = first["config"]
        self.assertIn("# personal", text)
        self.assertNotIn(first["key"], text)
        doc = tomlkit.parse(text)
        self.assertEqual(doc["model"], "existing")
        self.assertEqual(first["ids"], ["model-A", "model-B"])
        provider = doc["model_providers"][auth.PROVIDER]
        self.assertEqual(provider["base_url"], "https://mock.invalid/v1")
        key_file = provider["auth"]["args"][0].split("/")[-1]
        cat_file = doc["model_catalog_json"].split("/")[-1]
        self.state.update(config=text, keys=[key_file])
        self.assertEqual(auth.status(self.state)["mode"], "api_key")
        rotated = self.apply(self.api)
        self.assertCountEqual(rotated["retire"], [key_file, cat_file])
        self.assertNotEqual(rotated["generation"], first["generation"])
        self.state["keys"] = []
        self.assertEqual(auth.status(self.state)["mode"], "missing_key")
        restored = self.apply(auth.AuthChoice(mode="chatgpt"))
        self.assertNotIn("key", restored)
        self.assertCountEqual(restored["retire"], [key_file, cat_file])
        self.assertNotIn("autodl-", restored["config"])
        self.assertEqual(tomlkit.parse(restored["config"])["model_provider"], "openai")
        self.assertNotIn(first["key"], str(self.job.mock_calls))

    def test_native_and_missing_directory_do_not_pin_model(self):
        self.state["config"] = ""
        for kind in ("native", "unavailable"):
            self.state["directory"] = {"kind": kind, "count": 3}
            payload = self.apply(self.api)
            doc = tomlkit.parse(payload["config"])
            self.assertNotIn("model", doc)
            self.assertNotIn("ids", payload)
            self.assertEqual("model_catalog_url" in doc["model_providers"][auth.PROVIDER], kind == "native")

    def test_api_key_save_only_inspects_and_applies_for_new_and_saved_instances(self):
        for saved in (False, True):
            with self.subTest(saved=saved), patch.object(auth, "remote", side_effect=[self.state, {}]) as rpc:
                auth.configure(self.instance, self.job, self.api, saved=saved)
                self.assertEqual([call.args[1] for call in rpc.call_args_list], ["inspect", "apply"])

    def test_existing_auth_reused_and_failed_switch_does_not_apply(self):
        self.state["login"] = "openai_key"
        with patch.object(auth, "remote", return_value=self.state) as rpc, patch.object(codex, "device_code_login") as login:
            auth.configure(self.instance, self.job, auth.AuthChoice())
            login.assert_not_called()
            self.job.confirm.assert_not_called()
            login.return_value = False
            with self.assertRaises(Failure):
                auth.configure(self.instance, self.job, auth.AuthChoice(mode="chatgpt"), saved=True)
            self.assertTrue(all(call.args[1] == "inspect" for call in rpc.call_args_list))

    def test_chatgpt_already_active_requires_only_status_inspection(self):
        with patch.object(auth, "remote", return_value=self.state) as rpc, patch.object(codex, "device_code_login") as login:
            auth.configure(self.instance, self.job, auth.AuthChoice(mode="chatgpt"), saved=True)
        rpc.assert_called_once_with(self.instance, "inspect")
        login.assert_not_called()
        self.job.ok.assert_called_once_with("此实例已在使用 ChatGPT 账号。")

    def test_explicit_relogin_verifies_login_without_editing_provider(self):
        choice = auth.AuthChoice(mode="chatgpt")
        for final_mode in ("chatgpt", "none"):
            with self.subTest(final_mode=final_mode), patch.object(codex, "device_code_login", return_value=True) as login, \
                 patch.object(auth, "remote", side_effect=[self.state, {**self.state, "login": final_mode}]) as rpc:
                if final_mode == "chatgpt":
                    auth.configure(self.instance, self.job, choice, saved=True, reauthenticate=True)
                else:
                    with self.assertRaisesRegex(Failure, "未完成 ChatGPT 授权"):
                        auth.configure(self.instance, self.job, choice, saved=True, reauthenticate=True)
                login.assert_called_once_with(self.instance, self.job)
                self.assertEqual([call.args for call in rpc.call_args_list], [(self.instance, "inspect")] * 2)

    def test_stale_relogin_does_not_switch_active_provider(self):
        self.state["config"] = 'model_provider = "another-provider"\n'
        with patch.object(auth, "remote", return_value=self.state) as rpc, patch.object(codex, "device_code_login") as login:
            with self.assertRaisesRegex(Failure, "当前认证方式已变化"):
                auth.configure(self.instance, self.job, auth.AuthChoice(mode="chatgpt"), saved=True, reauthenticate=True)
        login.assert_not_called()
        rpc.assert_called_once_with(self.instance, "inspect")

    def test_user_catalog_and_unmanaged_provider_are_preserved(self):
        self.state["config"] = 'model_catalog_json = "/custom/catalog"\n'
        self.assertNotIn("ids", self.apply(self.api))
        self.state["config"] += '[model_providers.autodl-toolkit]\nname = "custom"\n'
        with self.assertRaises(Failure):
            self.apply(self.api)

    def test_invalid_inputs_and_stdin_only_transport(self):
        for url in ("http://public.invalid", "https://user:pass@test.invalid", "https://a/#key",
                    "https://a/?key=123", "https://a:99999", "https://a/\nnext"):
            with self.subTest(url=url), self.assertRaises(Failure):
                auth.checked_url(url)
        with patch.object(auth, "ssh_command", side_effect=lambda i, c, **kw: ["ssh", i.target, c]) as command, \
             patch.object(auth, "run", return_value=(0, '{"ok":true}', "")) as run:
            auth.remote(self.instance, "inspect", key="sample-dummy-key")
        self.assertNotIn("sample-dummy-key", str(run.call_args.args))
        self.assertIs(command.call_args.kwargs["accept_new"], False)
        self.assertEqual(json.loads(run.call_args.kwargs["input_bytes"])["key"], "sample-dummy-key")


class RemoteTests(unittest.TestCase):
    def test_cli_status_and_provider_errors_never_echo_a_key(self):
        secret = "fake-key-only-for-tests"
        with tempfile.TemporaryDirectory() as tmp, patch.object(remote_auth.shutil, "which", return_value="codex"), \
             patch.object(remote_auth.subprocess, "run", return_value=Mock(returncode=0,
                          stdout=("Logged in using an API key - " + secret).encode())):
            state = remote_auth.inspect(Path(tmp), {})
            self.assertEqual(auth.status(state)["mode"], "openai_key")
            self.assertNotIn(secret, str(state))
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps({"data":[{"id":secret}]}).encode())
        with patch.object(remote_auth, "build_opener", return_value=opener), self.assertRaises(remote_auth.AuthError) as error:
            remote_auth.model_directory("https://mock.invalid/v1", secret, "0.1.2")
        self.assertNotIn(secret, str(error.exception))

    def test_model_responses_errors_and_no_redirect(self):
        native = {"models": [{"slug": "a", "visibility": "list", "supported_in_api": True}]}
        for data, expected in [({"data": [{"id": "a"}, {"id": "a"}, {"id": "b"}]}, {"kind": "ids", "ids": ["a", "b"]}),
                               (native, {"kind": "native", "count": 1, "ids": ["a"]})]:
            opener = Mock()
            opener.open.return_value = io.BytesIO(json.dumps(data).encode())
            with patch.object(remote_auth, "build_opener", return_value=opener), \
                    patch.object(remote_auth.subprocess, "check_output", return_value=json.dumps(native).encode()):
                self.assertEqual(remote_auth.model_directory("https://mock.invalid/v1", "dummy", "0.1.2"), expected)
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer dummy")
            self.assertEqual(request.full_url, "https://mock.invalid/v1/models?client_version=0.1.2")
        self.assertIsNone(remote_auth.NoRedirect().redirect_request(None))
        for code in (302, 401, 403, 404):
            opener.open.side_effect = HTTPError(request.full_url, code, "private info", {}, None)
            with patch.object(remote_auth, "build_opener", return_value=opener):
                if code == 404:
                    self.assertEqual(remote_auth.model_directory("https://mock.invalid", "dummy", "")["kind"], "unavailable")
                else:
                    with self.assertRaisesRegex(remote_auth.AuthError, str(code)):
                        remote_auth.model_directory("https://mock.invalid", "dummy", "")

    def test_native_catalog_requires_unique_slugs_and_cli_acceptance(self):
        with patch.object(remote_auth.subprocess, "check_output", side_effect=OSError("private diagnostic")) as cli:
            for slugs in (["  "], ["a", "a"]):
                with self.assertRaisesRegex(remote_auth.AuthError, "slug"):
                    remote_auth.validate_native_catalog(b"{}", [{"slug": s} for s in slugs])
            cli.assert_not_called()
            with self.assertRaisesRegex(remote_auth.AuthError, "CLI 无法解析") as error:
                remote_auth.validate_native_catalog(b'{"models":[{"slug":"a"}]}', [{"slug": "a"}])
            self.assertNotIn("private diagnostic", str(error.exception))

    def test_retired_inference_action_is_rejected(self):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run([sys.executable, remote_auth.__file__], input='{"action":"test_responses"}',
                                    capture_output=True, text=True, check=True, timeout=10,
                                    env=dict(os.environ, CODEX_HOME=home))
            self.assertEqual(json.loads(result.stdout), {"error": "未知的远端认证操作。"})
            self.assertEqual(list(Path(home).iterdir()), [])

    def test_config_link_boundary_precedes_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "codex"
            home.mkdir()
            config, outside = home / "config.toml", Path(tmp) / "other.toml"
            outside.write_text("user settings", encoding="utf8")
            try:
                config.symlink_to(outside)
            except OSError:
                original = Path.resolve
                self.enterContext(patch.object(Path, "resolve", lambda p: outside if p == config else original(p)))
            with patch.object(remote_auth.shutil, "which", return_value="codex"), \
                    patch.object(remote_auth, "config_bytes") as read, self.assertRaisesRegex(remote_auth.AuthError, "CODEX_HOME"):
                remote_auth.inspect(home, {})
            read.assert_not_called()
            self.assertEqual(outside.read_text(encoding="utf8"), "user settings")

    def test_atomic_write_rollback_and_conflict(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        if os.name == "nt":  # 在 Windows 上模拟 Linux 的目录 flock，仅用临时文件执行实际写入和原子替换
            self.enterContext(patch.dict(sys.modules, fcntl=Mock()))
            self.enterContext(patch.object(os, "geteuid", return_value=home.stat().st_uid, create=True))
            original_stat = Path.stat
            def stat(path, *args, **kwargs):
                result = original_stat(path, *args, **kwargs)
                if path == home:
                    fields = list(result)
                    fields[0] &= ~0o022
                    return os.stat_result(fields)
                return result
            self.enterContext(patch.object(Path, "stat", stat))
            real_open = os.open
            self.enterContext(patch.object(os, "open", side_effect=lambda path, flags, *args, **kw:
                real_open(str(home / ".lock"), os.O_CREAT | os.O_RDWR) if path == str(home)
                else real_open(path, flags, *args, **kw)))
        self.enterContext(patch.object(remote_auth.subprocess, "check_output", return_value=b'{"models":[]}'))
        data = dict(config="new", digest=hashlib.sha256(b"").hexdigest(), ids=["a","b"],
                    key="offline", generation="a"*32, retire=[])
        config = home / "config.toml"
        real_write = remote_auth.private_write
        def interrupted(path, content):
            if path == config:
                raise OSError("interrupted")
            real_write(path, content)
        with patch.object(remote_auth, "private_write", side_effect=interrupted), self.assertRaises(OSError):
            remote_auth.apply(home, data)
        self.assertEqual(list(home.glob("autodl-*")), [])
        remote_auth.apply(home, data)
        self.assertEqual(config.read_text(), "new")
        key = next(home.glob("autodl-key-*"))
        self.assertEqual(key.read_text(), "offline")
        if os.name != "nt":
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        models = json.loads(next(home.glob("autodl-models-*")).read_text())["models"]
        self.assertEqual([m["slug"] for m in models], ["a", "b"])
        with self.assertRaisesRegex(remote_auth.AuthError, "变化"):
            remote_auth.apply(home, data)
        # Revalidate the destination under the write lock, even if the digest still matches.
        with tempfile.TemporaryDirectory() as elsewhere:
            outside = Path(elsewhere) / "personal.toml"
            outside.write_text("new", encoding="utf8")
            resolve = Path.resolve
            with patch.object(Path, "resolve", lambda path: outside if path == config else resolve(path)), \
                 patch.object(remote_auth, "private_write") as write, self.assertRaisesRegex(remote_auth.AuthError, "CODEX_HOME"):
                remote_auth.apply(home, dict(data, digest=hashlib.sha256(b"new").hexdigest(), generation="b"*32))
            write.assert_not_called()
            self.assertEqual(outside.read_text(encoding="utf8"), "new")


if __name__ == "__main__":
    unittest.main()
