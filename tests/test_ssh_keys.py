"""SSH 密钥生命周期回归。所有文件和远端授权均为临时测试数据。"""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_api import PANEL, TempPaths, asgi
from sshmgr import config, flows, identity, keys, remote_keys, store
from sshmgr.config import Failure, Reporter

A = "ssh-ed25519 AAAA"
B = "ssh-ed25519 BBBB"
OTHER = b"ssh-rsa CCCC shared\n"


class KeyLifecycleTests(TempPaths):
    def setUp(self):
        super().setUp()
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        self.enterContext(patch("test_api.LOOP", loop))
        self.job = Reporter()
        self.instance = store.Instance("Box", "root", "fixture.invalid", 2222, key_name="A", public_key=A)
        store.save_instance(self.instance, self.job)
        self.selected = self.enterContext(patch.object(flows, "default_key", return_value=identity.key_path("B")))
        self.files = {"A": A, "B": B}
        self.authorized = OTHER + A.encode() + b" old comment\n"
        self.installs = []

        def local(job, inst, **kwargs):
            if inst.key_name not in self.files:
                raise identity.UnusableKey("file missing")
            return self.files[inst.key_name]

        def accepted(inst, job):
            return remote_keys.edit_keys(self.authorized, "remove", self.files[inst.key_name].encode()) != self.authorized

        def install(inst, public, job):
            self.installs.append(inst.key_name)
            self.authorized = remote_keys.edit_keys(self.authorized, "add", public.encode())

        def revoke(inst, public, *, verify_denied=False):
            self.assertTrue(accepted(inst, self.job))
            self.authorized = remote_keys.edit_keys(self.authorized, "remove", public.encode())
            if verify_denied:
                self.assertFalse(accepted(inst, self.job))

        self.enterContext(patch.object(flows, "require_tools"))
        self.enterContext(patch.object(flows, "ensure_key_pair", side_effect=local))
        self.probe = self.enterContext(patch.object(flows, "test_key_auth", side_effect=accepted))
        self.install = self.enterContext(patch.object(flows, "install_public_key", side_effect=install))
        self.revoke = self.enterContext(patch.object(flows, "revoke_public_key", side_effect=revoke))
        self.real_revoke = keys.revoke_public_key
        self.enterContext(patch.object(keys, "revoke_public_key", side_effect=revoke))
        self.enterContext(patch.object(flows, "complete_setup",
                                     side_effect=lambda inst, job, *args: store.save_instance(inst, job)))

    def initialize(self):
        flows.initialize(self.job, "new", "root", self.instance.host, 2222, "Box")

    def delete(self):
        body = {"host": self.instance.host, "port": 2222, "name": "Box", "mode": 3,
                "instance_id": store.instance_id(self.instance), "revoke_key": True}
        with patch.object(identity, "public_line", side_effect=lambda path: self.files[path.name]):
            return asgi("POST", "/api/ssh/instances/delete", body, PANEL)[0]

    def test_delete_reinitialize_a_b_a_each_requires_password_deployment(self):
        for name in ("B", "A"):
            self.assertEqual(self.delete(), 200)
            self.assertEqual(self.authorized, OTHER)
            self.selected.return_value = identity.key_path(name)
            self.initialize()
            self.assertEqual(store.load_instances()[0].key_name, name)
        self.assertEqual(self.installs, ["B", "A"])

    def test_missing_private_key_revokes_recorded_public_only_after_b_verified(self):
        del self.files["A"]
        self.authorized += B.encode() + b"\n"
        flows.connect_saved(self.job, self.instance)
        self.assertEqual(self.authorized, OTHER + B.encode() + b"\n")
        self.assertEqual(self.installs, [])
        self.assertEqual(store.load_instances()[0].public_key, B)

    def test_server_rejects_a_and_b_needs_password(self):
        self.authorized = OTHER
        self.initialize()
        self.assertEqual(self.installs, ["B"])
        self.assertEqual(store.load_instances()[0].key_name, "B")

    def test_failed_replacement_keeps_binding_and_old_authorization(self):
        del self.files["A"]
        self.install.side_effect = Failure("password cancelled")
        with self.assertRaises(Failure):
            self.initialize()
        self.revoke.assert_not_called()
        self.assertIn(A.encode(), self.authorized)
        self.assertEqual(store.load_instances()[0].key_name, "A")

    def test_offline_does_not_replace_and_delete_retains_local_state(self):
        self.probe.side_effect = Failure("timeout")
        with self.assertRaisesRegex(Failure, "timeout"):
            self.initialize()
        self.selected.assert_not_called()
        self.install.assert_not_called()
        with patch.object(keys, "revoke_public_key", side_effect=Failure("offline")), \
             patch("sshmgr.api.stop_tunnel") as stop, patch("sshmgr.api.remove_alias_for") as alias:
            self.assertEqual(self.delete(), 409)
            stop.assert_not_called()
            alias.assert_not_called()
        self.assertEqual(store.load_instances()[0], self.instance)

    def test_deleting_record_with_same_remote_account_and_key_is_blocked(self):
        other = replace(self.instance, name="Other")
        config.INSTANCES_FILE.write_text(json.dumps([i.to_record() for i in (self.instance, other)]))
        self.assertEqual(self.delete(), 409)
        self.assertEqual(len(store.load_instances()), 2)

    def test_other_host_with_same_name_does_not_revoke_keys(self):
        del self.files["A"]
        flows.initialize(self.job, "clone", "root", "other.invalid", 22, "Box")
        self.revoke.assert_not_called()

    def test_auth_probe_classifies_transport_and_authentication_separately(self):
        for message in ("Connection timed out", "Connection refused", "Permission denied opening socket"):
            with patch.object(keys, "run_ssh", return_value=(255, "", message)), self.assertRaises(Failure):
                keys.test_key_auth(self.instance, self.job)
        with patch.object(keys, "run_ssh", return_value=(255, "", "root@fixture.invalid: Permission denied (publickey).")):
            self.assertFalse(keys.test_key_auth(self.instance, self.job))

    def test_matching_respects_options_comments_and_duplicates(self):
        untouched = b"# ssh-ed25519 AAAA\nssh-rsa CCCC comment ssh-ed25519 AAAA\n"
        source = untouched + b'command="with spaces",no-pty ssh-ed25519 AAAA personal\nssh-ed25519 AAAA\n'
        self.assertEqual(remote_keys.edit_keys(source, "add", A.encode()), source)
        self.assertEqual(remote_keys.edit_keys(source, "remove", A.encode()), untouched)
        self.assertEqual(remote_keys.edit_keys(untouched, "remove", A.encode()), untouched)

    def test_authorized_file_replacement_failure_preserves_contents(self):
        path = Path(self.temp.name) / "authorized_keys"
        path.write_bytes(OTHER)
        owner = path.stat().st_uid
        with patch.object(remote_keys.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            remote_keys.update_file(path, "add", A.encode(), owner)
        self.assertEqual(path.read_bytes(), OTHER)
        remote_keys.update_file(path, "add", A.encode(), owner)
        remote_keys.update_file(path, "add", A.encode(), owner)
        self.assertEqual(path.read_bytes().count(A.encode()), 1)
        remote_keys.update_file(path, "remove", A.encode(), owner)
        self.assertEqual(path.read_bytes(), OTHER)

    def test_alternate_authorization_after_revoke_is_reported(self):
        # 这里调用实际撤销函数，唯独替换 SSH 传输。
        client = MagicMock()
        with patch.object(keys, "connect", return_value=client), patch.object(keys, "edit_authorization") as edit, \
             self.assertRaisesRegex(Failure, "仍接受"):
            self.real_revoke(self.instance, A, verify_denied=True)
        edit.assert_called_once_with(client.__enter__.return_value, "remove", A)

    def test_authentication_timeout_during_exact_key_probe_is_not_a_rejection(self):
        failure = keys.paramiko_module().AuthenticationException("Authentication timeout.")
        with patch.object(keys, "connect", side_effect=failure), self.assertRaises(Failure):
            keys._accepts_identity(self.instance)

    def test_named_generation_delete_validation_and_recovery(self):
        path = "/api/ssh/keys/"
        generation = {"name": "测试 key"}
        marker = b"-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-fixture"

        def generate(dest):
            if dest.exists():
                raise Failure("已存在")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(marker)
            dest.with_name(dest.name + ".pub").write_text(B + " comment")

        for invalid in ("../bad", "C:\\key", "NUL", "config", "bad.pub"):
            self.assertEqual(asgi("POST", path + "generate", {"name": invalid}, PANEL)[0], 400)
        with patch.object(identity, "_generate", side_effect=generate):
            self.assertEqual(asgi("POST", path + "generate", generation, PANEL)[0], 200)
            self.assertEqual(asgi("POST", path + "generate", generation, PANEL)[0], 400)
        self.assertEqual(asgi("POST", path + "delete", generation)[0], 403)
        selected = identity.default_key()
        archive = Path(self.temp.name) / "mock-system-bin"
        archive.mkdir()

        def recycle(paths):
            for file in paths:
                file.rename(archive / file.name)

        with patch.object(identity, "public_line", return_value=B), \
             patch.object(identity, "recycle_files", side_effect=recycle) as recycle_call:
            status, _, result = asgi("POST", path + "delete", generation, PANEL)
        self.assertEqual(status, 200)
        recycle_call.assert_called_once_with([selected.with_name(selected.name + ".pub"), selected])
        self.assertNotIn(selected.name, json.loads(result)["keys"])
        self.assertFalse((selected.parent / ".autodl-trash").exists())
        self.assertEqual((archive / selected.name).read_bytes(), marker)
        self.assertTrue((archive / (selected.name + ".pub")).exists())
        self.assertFalse(selected.exists())
        self.assertNotIn("private-fixture", str(result))
        identity.key_path("A").write_bytes(marker)
        self.assertEqual(asgi("POST", path + "delete", {"name": "A"}, PANEL)[0], 409)
        self.assertTrue(identity.key_path("A").exists())

    def test_recycle_failure_preserves_default_and_supports_retry(self):
        path = identity.key_path("test-key")
        path.parent.mkdir()
        path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfixture")
        public = path.with_suffix(".pub")
        public.write_text(B)
        archive = Path(self.temp.name) / "mock-system-bin"
        archive.mkdir()

        def interrupted(paths):
            public.rename(archive / public.name)
            raise OSError("access denied")

        with patch.object(identity, "public_line", return_value=B):
            identity.configure(path.name)
            with patch.object(identity, "recycle_files", side_effect=interrupted), self.assertRaisesRegex(Failure, "私钥仍在原处"):
                identity.delete_local(path.name, [])
        self.assertEqual(identity.default_key(), path)
        self.assertTrue(path.exists())
        with patch.object(identity, "recycle_files", side_effect=lambda paths: path.rename(archive / path.name)) as retry:
            identity.delete_local(path.name, [])
        retry.assert_called_once_with([path])
        self.assertNotEqual(identity.default_key(), path)

    def test_mismatched_public_file_stays_in_place_on_recycle_failure(self):
        path = identity.key_path("test-key")
        path.parent.mkdir()
        path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfixture")
        public = path.with_suffix(".pub")
        public.write_text(A)
        with patch.object(identity, "public_line", return_value=B), \
             patch.object(identity, "recycle_files", side_effect=OSError("bin unavailable")) as recycle_call:
            with self.assertRaisesRegex(Failure, "Windows 回收站"):
                identity.delete_local(path.name, [])
        recycle_call.assert_called_once_with([path])
        self.assertTrue(path.exists())
        self.assertEqual(public.read_text(), A)
