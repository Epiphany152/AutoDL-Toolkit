"""Verify the desktop control socket, its server's environment, and targeted recovery offline."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from sshmgr import codex, remote_desktop as desktop
from sshmgr.store import new_instance


class DesktopProxyTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temp)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=temp))
        self.enterContext(patch.object(desktop, "PROC", root))
        self.peer = self.enterContext(patch.object(desktop, "socket_peer", return_value=44))
        self.proc = root / "44"
        self.proc.mkdir()
        (self.proc / "stat").write_bytes(b"44 (codex) S " + b"0 " * 18 + b"98765 0")
        (self.proc / "cmdline").write_bytes(b"codex\0app-server\0--listen\0unix://\0")
        (self.proc / "exe").touch()
        managed = root / "app-server-daemon"
        managed.mkdir()
        self.record = managed / "daemon.pid"
        self.record.write_text('{"pid":44}')
        self.info = {"status": "running", "backend": "pid", "socketPath": "/test/control.sock",
                     "appServerVersion": "0.172.0", "managedCodexPath": str(self.proc / "exe")}
        self.daemon = self.enterContext(patch.object(desktop, "daemon", return_value=self.info))
        self.http = self.enterContext(patch.object(desktop, "http_status", return_value=401))
        self.port = 51234
        self.proxy = f"http://127.0.0.1:{self.port}"
        self.environ = self.proc / "environ"
        self.environ.write_bytes(b"https_proxy=http://127.0.0.1:7897\0OTHER=private-fixture\0")

    def test_account_reply_and_fresh_client_environment_do_not_mask_stale_server(self):
        with patch.dict(os.environ, HTTPS_PROXY=self.proxy):
            result = desktop.diagnose(self.port)
        self.assertEqual(result, {"account_http": 401, "server": "different", "owner": "daemon", "identity": "44:98765"})
        self.http.assert_called_once_with(desktop.ACCOUNT_ROUTE, self.proxy)
        self.assertNotIn("private-fixture", json.dumps(result))
        self.environ.write_bytes(f"https_proxy={self.proxy}\0no_proxy=localhost\0".encode())
        self.assertEqual(desktop.diagnose(self.port)["server"], "current")
        self.environ.write_bytes(f"HTTPS_PROXY={self.proxy}\0no_proxy=.chatgpt.com\0".encode())
        self.assertEqual(desktop.diagnose(self.port)["server"], "different")

    def test_recovery_sets_live_port_in_restart_environment_and_rechecks_actual_server(self):
        def lifecycle(action, env, timeout):
            if action == "restart":
                self.assertTrue(all(env[key] == self.proxy for key in desktop.PROXY_KEYS))
                self.assertEqual(env["NO_PROXY"], env["no_proxy"])
                self.assertEqual(env["CODEX_HOME"], str(self.proc.parent))
                self.environ.write_bytes(b"\0".join(f"{k}={env[k]}".encode() for k in desktop.PROXY_KEYS))
                return {"status": "restarted"}
            return self.info

        self.daemon.side_effect = lifecycle
        self.http.return_value = 200
        state = desktop.diagnose(self.port, "44:98765", "daemon")
        self.assertEqual(state["server"], "current")
        self.assertEqual([c.args[0] for c in self.daemon.call_args_list], ["version", "restart", "version"])
        self.http.assert_called_once_with("https://chatgpt.com", self.proxy)

    def test_unverified_or_changed_owner_and_lost_proxy_never_restart(self):
        self.http.return_value = 200
        for expected in ("44:1111", "55:98765"):
            self.assertEqual(desktop.diagnose(self.port, expected, "daemon")["server"], "changed")
        self.record.write_text('{"pid":55}')
        self.assertNotIn("identity", desktop.diagnose(self.port))
        self.assertEqual(desktop.diagnose(self.port, "44:98765", "daemon")["server"], "changed")
        self.record.write_text('{"pid":44}')
        (self.proc / "cmdline").write_bytes(b"codex\0app-server\0proxy\0")
        self.assertEqual(desktop.diagnose(self.port)["server"], "unknown")
        self.assertEqual(desktop.diagnose(self.port, "44:98765", "daemon")["server"], "changed")
        self.http.return_value = None
        self.assertEqual(desktop.diagnose(self.port, "44:98765", "daemon")["server"], "proxy_lost")
        self.assertTrue(all(call.args[0] == "version" for call in self.daemon.call_args_list))

    def test_failed_socket_handshake_is_independent_of_account_route(self):
        self.daemon.side_effect = subprocess.CalledProcessError(1, ["codex"])
        self.assertEqual(desktop.diagnose(self.port), {"server": "unavailable", "account_http": 401})
        self.peer.assert_not_called()

    def test_log_directory_error_exposes_only_the_evidence_from_daemon(self):
        self.daemon.side_effect = subprocess.CalledProcessError(
            1, ["codex"], stderr=b"failed to create log directory /private-value: Permission denied")
        self.assertEqual(desktop.diagnose(self.port), {"server": "log_denied", "account_http": 401})

    def test_direct_desktop_requires_its_socket_cli_startup_lock_and_both_logs(self):
        control = self.proc.parent / "app-server-control"
        control.mkdir()
        (control / "app-server-startup.lock").touch()
        log = control / "app-server.log"
        log.touch()
        (self.proc / "fd").mkdir()
        for fd in ("1", "2"):
            os.link(log, self.proc / "fd" / fd)
        self.info.update(backend=None, socketPath=str(control / "app-server-control.sock"))
        with patch.object(desktop.shutil, "which", return_value=str(self.proc / "exe")):
            self.assertEqual(desktop.diagnose(self.port)["owner"], "desktop")
            (self.proc / "fd/2").unlink()
            (self.proc / "fd/2").touch()
            self.assertNotIn("identity", desktop.diagnose(self.port))

    def test_desktop_recovery_uses_pinned_handle_and_verifies_new_listener(self):
        before = {"server": "different", "owner": "desktop", "identity": "44:98765"}
        after = {"server": "current", "owner": "desktop", "identity": "55:112233"}
        self.http.return_value = 200
        self.enterContext(patch.dict(os.environ, HTTPS_PROXY=self.proxy, https_proxy=self.proxy, NO_PROXY="", no_proxy=""))
        with patch.object(desktop, "server_state", side_effect=[before, before, after]), \
                patch.object(desktop.os, "open", return_value=33) as pin, patch.object(desktop.os, "close") as close, \
                patch.object(desktop, "signal_peer") as notify, patch.object(desktop.time, "sleep"):
            self.assertEqual(desktop.diagnose(self.port, before["identity"], "desktop"), after)
            pin.assert_called_once_with(self.proc, os.O_RDONLY)
            notify.assert_called_once_with(33, desktop.signal.SIGTERM)
            close.assert_called_once_with(33)
        with patch.object(desktop, "server_state", side_effect=[before, after]), \
                patch.object(desktop.os, "open", return_value=34), patch.object(desktop.os, "close"), \
                patch.object(desktop, "signal_peer") as notify:
            self.assertEqual(desktop.diagnose(self.port, before["identity"], "desktop"), {"server": "changed"})
            notify.assert_not_called()
        self.daemon.assert_not_called()

    def test_job_asks_only_for_verified_stale_server_and_checks_recovery(self):
        instance = new_instance("root", "host.invalid", 22, "fixture")
        instance.remote_proxy_port = self.port
        for state, identity, accept, expected in (("current", "44:98765", True, 1),
                                                 ("different", None, True, 1),
                                                 ("different", "44:98765", False, 1),
                                                 ("different", "44:98765", True, 2)):
            reporter = Mock()
            reporter.confirm.return_value = accept
            before = {"server": state, "identity": identity, "owner": "daemon", "account_http": 403}
            with self.subTest(state=state, identity=identity, accept=accept), \
                    patch.object(codex, "_desktop_probe", side_effect=[before, {"server": "current"}]) as probe:
                codex.check_desktop(instance, reporter)
                self.assertEqual(probe.call_count, expected)
                self.assertEqual(reporter.confirm.called, state == "different" and identity is not None)
                if expected == 2:
                    probe.assert_called_with(instance, reporter, identity, "daemon")
                    self.assertIn(str(self.port), reporter.ok.call_args.args[0])
