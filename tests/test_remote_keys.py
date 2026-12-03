"""Run the shipped key editor over loopback SSH, with disposable identities and a private remote HOME."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

import paramiko

from test_api import PANEL, TempPaths, asgi
from test_remote_install import BASH
from sshmgr import config, flows, keys, proc, store


class Account(paramiko.ServerInterface):
    password = "ephemeral-test-password"

    def __init__(self, authorized):
        self.authorized = authorized
        self.exec_requested = threading.Event()

    def get_allowed_auths(self, username):
        return "publickey,password"

    def check_auth_password(self, username, password):
        if username == "fixture" and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        expected = [key.get_name().encode(), key.get_base64().encode()]
        if username == "fixture" and self.authorized.is_file():
            for row in self.authorized.read_bytes().splitlines():
                if row.split()[:2] == expected:
                    return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        self.command = command.decode("utf8")
        self.exec_requested.set()
        return True


class ShellSession(socketserver.BaseRequestHandler):
    def handle(self):
        fixture = self.server
        account = Account(fixture.authorized)
        with paramiko.Transport(self.request) as transport:
            transport.add_server_key(fixture.host_key)
            try:
                transport.start_server(server=account)
            except (EOFError, ConnectionResetError):
                return  # OpenSSH can close an abandoned connection during negotiation.
            while transport.is_active():
                channel = transport.accept(5)
                if channel is None:
                    return  # An authentication-only probe closes without requesting a session.
                with channel:
                    self.run_command(channel, account, fixture)

    def run_command(self, channel, account, fixture):
        if not account.exec_requested.wait(5):
            return
        account.exec_requested.clear()
        channel.settimeout(15)
        # OpenSSH need not send EOF before a command that never reads stdin exits.
        data = b""
        if not account.command.startswith("printf "):
            with channel.makefile("rb") as stream:
                data = fixture.shell_prelude + stream.read()
        done = subprocess.run([str(BASH), "--noprofile", "--norc", "-c", account.command],
                              input=data, capture_output=True, timeout=20,
                              cwd=fixture.remote_home, env=fixture.shell_env)
        if done.stdout:
            channel.sendall(done.stdout)
        if done.stderr:
            channel.sendall_stderr(done.stderr)
        channel.send_exit_status(done.returncode)


class LocalSSHServer(socketserver.ThreadingTCPServer):
    def handle_error(self, request, client_address):
        self.errors.append(repr(sys.exception()))


@unittest.skipUnless(BASH and Path(BASH).is_file(), "需要 Bash 或 Git Bash 执行远端脚本")
class RemoteKeyTests(TempPaths):
    @classmethod
    def setUpClass(cls):
        cls.host_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        super().setUp()
        remote_home = Path(self.temp.name) / "remote home"
        remote_home.mkdir()
        home = remote_home.as_posix()
        if os.name == "nt":
            home = "/" + home[0].lower() + home[2:]
        server = LocalSSHServer(("127.0.0.1", 0), ShellSession)
        server.errors = []
        server.host_key = self.host_key
        server.remote_home = remote_home
        server.authorized = remote_home / ".ssh" / "authorized_keys"
        server.shell_env = dict(os.environ, HOME=home, USERPROFILE=str(remote_home), BASH_ENV="", ENV="",
                                LC_ALL="C", PATH="/usr/bin:/bin")
        server.shell_prelude = b""
        self.server = server
        self.authorized = server.authorized
        self.host, self.port = server.server_address
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.instance = store.new_instance("fixture", self.host, self.port, "Box")
        self.instance.key_name = "autodl_toolkit"
        config.KNOWN_HOSTS.parent.mkdir()
        hosts = paramiko.HostKeys()
        hosts.add(f"[{self.host}]:{self.port}", self.host_key.get_name(), self.host_key)
        hosts.save(str(config.KNOWN_HOSTS))

    def tearDown(self):
        try:
            self.server.shutdown()
            self.server.server_close()
            self.assertEqual(self.server.errors, [], "SSH 测试服务端出现异常")
        finally:
            super().tearDown()

    def test_password_setup_then_verified_revoke_through_delete_api(self):
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        self.enterContext(patch("test_api.LOOP", loop))
        reporter = config.Reporter()
        password = self.enterContext(patch.object(reporter, "password", return_value=Account.password))

        def probe(instance, command, timeout):
            # OpenSSH must not consult or update the developer's SSH config, agent or known_hosts.
            ssh = proc.ssh_command(instance, command, accept_new=False)
            ssh[1:1] = ["-o", "IdentityAgent=none", "-o", "GlobalKnownHostsFile=none",
                        "-o", f'UserKnownHostsFile="{config.KNOWN_HOSTS.as_posix()}"']
            return proc.run(ssh, timeout=timeout)

        self.enterContext(patch.object(keys, "run_ssh", side_effect=probe))
        self.enterContext(patch.object(flows, "complete_setup",
                                      side_effect=lambda i, job, auth, **kw: store.save_instance(i, job, **kw)))
        self.assertFalse(self.authorized.exists())
        flows.initialize(reporter, "new", "fixture", self.host, self.port, "Box")
        password.assert_called_once()
        instance, = store.load_instances()
        self.assertTrue(keys._accepts_identity(instance))
        self.assertEqual(self.authorized.read_bytes().split()[:2], instance.public_key.encode().split())

        body = dict(host=self.host, port=self.port, name="Box", instance_id=store.instance_id(instance),
                    mode=3, revoke_key=True)
        stop = self.enterContext(patch("sshmgr.api.stop_tunnel", return_value=False))
        self.enterContext(patch("sshmgr.api.remove_alias_for", return_value=False))
        self.server.shell_prelude = b"mv() { echo 'fixture-private-detail: Read-only file system' >&2; return 1; }\n"
        status, _, data = asgi("POST", "/api/ssh/instances/delete", body, PANEL)
        self.assertEqual(status, 409, data)
        self.assertIn("只读", data.decode())
        self.assertNotIn(b"fixture-private-detail", data)
        self.assertEqual(store.load_instances(), [instance])
        self.assertTrue(keys._accepts_identity(instance))
        stop.assert_not_called()

        self.server.shell_prelude = b""
        status, _, data = asgi("POST", "/api/ssh/instances/delete", body, PANEL)
        self.assertEqual(status, 200, data)
        self.assertEqual(store.load_instances(), [])
        self.assertEqual(self.authorized.read_bytes(), b"")
        self.assertFalse(keys._accepts_identity(instance))
        stop.assert_called_once()
        log = config.SESSION_LOG.read()
        for value in (Account.password, "fixture-private-detail", instance.public_key, "BEGIN OPENSSH PRIVATE KEY"):
            self.assertNotIn(value, log)

    def test_matching_preserves_unrelated_bytes_options_and_final_newline(self):
        key = "ssh-ed25519 AAAA"
        head = b"# comment ssh-ed25519 AAAA\r\nssh-rsa CCCC comment ssh-ed25519 AAAA\n"
        tail = b"ssh-rsa DDDD \xe6\xb5\x8b\xe8\xaf\x95"
        matching = b'command="two words \\"quoted\\"",no-pty ssh-ed25519 AAAA mine\r\nssh-ed25519 AAAA\n'
        self.authorized.parent.mkdir(mode=0o700)
        self.authorized.write_bytes(head + matching + tail)
        with keys.connect(self.instance, Account.password) as client:
            keys.edit_authorization(client, "add", key)
            self.assertEqual(self.authorized.read_bytes(), head + matching + tail)
            for _ in range(2):
                keys.edit_authorization(client, "remove", key)
                self.assertEqual(self.authorized.read_bytes(), head + tail)
            for _ in range(2):
                keys.edit_authorization(client, "add", key)
                self.assertEqual(self.authorized.read_bytes(), head + tail + b"\nssh-ed25519 AAAA autodl-toolkit\n")

    def test_busy_mount_preserves_inode_and_unrelated_authorizations(self):
        key = "ssh-ed25519 AAAA"
        head, tail = b"ssh-rsa CCCC ol\xc3\xa9\r\n", b"ssh-rsa DDDD tail\n"
        match = b'command="some words" ssh-ed25519 AAAA old\n'
        self.authorized.parent.mkdir(mode=0o700)
        self.authorized.write_bytes(head + match + tail + match)
        inode = self.authorized.stat().st_ino
        # Supply Linux mount metadata on Windows. The production parser, SSH and file I/O all run.
        (self.server.remote_home / "dir.fdinfo").write_text("mnt_id:\t10\n")
        (self.server.remote_home / "key.fdinfo").write_text("mnt_id:\t11\n")
        self.server.shell_prelude = (
            b'awk() { if [ "$2" = /proc/self/fdinfo/7 ]; then command awk "$1" "$HOME/dir.fdinfo" "$HOME/key.fdinfo"; '
            b'else command awk "$@"; fi; }\n'
        )
        with keys.connect(self.instance, Account.password) as client:
            keys.edit_authorization(client, "remove", key)
            disabled = b"#" + b" " * (len(match) - 2) + b"\n"
            expected = head + disabled + tail + disabled
            self.assertEqual(self.authorized.read_bytes(), expected)
            keys.edit_authorization(client, "add", key)
            self.assertEqual(self.authorized.read_bytes(), expected + b"ssh-ed25519 AAAA autodl-toolkit\n")
            self.assertEqual(self.authorized.stat().st_ino, inode)

    def test_interrupted_add_leaves_existing_file_intact_and_can_retry(self):
        self.authorized.parent.mkdir(mode=0o700)
        before = b"ssh-rsa CCCC still-authorized\n"
        self.authorized.write_bytes(before)
        self.server.shell_prelude = b"mv() { echo 'No space left on device' >&2; return 1; }\n"
        with keys.connect(self.instance, Account.password) as client:
            with self.assertRaisesRegex(config.Failure, "空间不足"):
                keys.edit_authorization(client, "add", "ssh-ed25519 AAAA")
            self.assertEqual(self.authorized.read_bytes(), before)
            self.assertEqual(list(self.authorized.parent.iterdir()), [self.authorized])
            self.server.shell_prelude = b""
            keys.edit_authorization(client, "add", "ssh-ed25519 AAAA")
            self.assertEqual(self.authorized.read_bytes(), before + b"ssh-ed25519 AAAA autodl-toolkit\n")

    def test_concurrent_deployments_keep_both_keys(self):
        start = threading.Barrier(2)
        self.server.shell_prelude = b'mv() { sleep 0.25; command mv "$@"; }\n'

        def add(public):
            with keys.connect(self.instance, Account.password) as client:
                start.wait(timeout=10)
                keys.edit_authorization(client, "add", public)

        public_keys = ["ssh-ed25519 AAAA", "ssh-ed25519 BBBB"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(add, public_keys))
        self.assertCountEqual(self.authorized.read_text().splitlines(), [k + " autodl-toolkit" for k in public_keys])

    def test_unsafe_authorization_file_fails_without_writing_or_leaking_its_contents(self):
        private = Path(self.temp.name) / "personal"
        private.write_bytes(b"fixture-private-detail")
        self.authorized.parent.mkdir(mode=0o700)
        os.link(private, self.authorized)
        with keys.connect(self.instance, Account.password) as client:
            for action in ("add", "remove"):
                with self.assertRaisesRegex(config.Failure, "硬链接") as caught:
                    keys.edit_authorization(client, action, "ssh-ed25519 AAAA")
                self.assertNotIn("fixture-private-detail", str(caught.exception))
        self.assertEqual(private.read_bytes(), b"fixture-private-detail")
