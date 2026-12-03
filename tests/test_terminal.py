"""本地终端的离线启动契约；不打开窗口或连接远程服务器。"""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sshmgr import config, terminal
from sshmgr.store import Instance


class TerminalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.system = self.root / "System32"
        self.ps = self.system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        self.ssh = self.system / "OpenSSH" / "ssh.exe"
        for binary in (self.ps, self.ssh):
            binary.parent.mkdir(parents=True)
            binary.touch()
        self.key = self.root / "O'Brien & 100%!;$(x) ‘测试’" / "ssh key"
        self.item = Instance("display & name", "alice", "gpu.example", 2022)
        self.enterContext(patch.dict(os.environ, SystemRoot=str(self.root)))
        self.enterContext(patch.object(terminal.sys, "platform", "win32"))
        self.enterContext(patch.object(config, "KEY_PATH", self.key))
        self.wt = self.enterContext(patch.object(terminal, "find_tool", return_value="wt.exe"))
        self.probe = self.enterContext(patch.object(terminal, "run", return_value=(0, "AUTODL_TERMINAL_READY\n", "")))
        self.spawn = self.enterContext(patch.object(terminal.subprocess, "Popen"))
        self.spawn.return_value.wait.return_value = 0

    def test_both_shells_launch_selected_interactive_ssh_in_a_new_tab(self):
        for shell in ("powershell", "cmd"):
            with self.subTest(shell=shell):
                self.assertIs(terminal.open_terminal(self.item, shell), True)
                args = self.spawn.call_args.args[0]
                self.assertEqual(args[:6], ["wt.exe", "-w", "0", "new-tab", "-d", "."])
                if shell == "cmd":
                    self.assertEqual(args[6:10], [str(self.system / "cmd.exe"), "/d", "/k", r".\powershell.exe"])
                    self.assertEqual(self.spawn.call_args.kwargs["cwd"], self.ps.parent)
                else:
                    self.assertEqual(args[6:8], [str(self.ps), "-NoExit"])
                self.assertEqual(args[-2], "-EncodedCommand")
                script = base64.b64decode(args[-1]).decode("utf-16le")
                prefix = "$launch = ConvertFrom-Json '"
                line = script.splitlines()[0]
                self.assertTrue(line.startswith(prefix) and line.endswith("'"))
                launch = json.loads(line[len(prefix):-1].replace("''", "'"))
                ssh = launch["args"]
                self.assertEqual((launch["exe"], ssh[-1]), (str(self.ssh), "alice@gpu.example"))
                self.assertEqual(ssh[ssh.index("-F") + 1], "none")
                self.assertEqual(ssh[ssh.index("-i")+1], str(self.key))
                self.assertEqual(ssh[ssh.index("-p")+1], "2022")
                for arg in ("StrictHostKeyChecking=accept-new", "IdentitiesOnly=yes", "BatchMode=no",
                            "-tt", "ClearAllForwardings=yes", "HostName=gpu.example"):
                    self.assertIn(arg, ssh)
                probe = self.probe.call_args.args[0]
                self.assertEqual((probe[0], probe[-2]), (str(self.ssh), self.item.target))
                self.assertEqual(probe[probe.index("-F") + 1], "none")
                self.assertIn("BatchMode=yes", probe)
                self.assertIn("StrictHostKeyChecking=accept-new", probe)
                self.assertIn("ClearAllForwardings=yes", probe)
                self.assertIn("-T", probe)

    def test_unreachable_or_unverified_instance_never_opens_a_window(self):
        for code, output, error, hint in [
            (255, "", "Connection refused", "开机"),
            (124, "", "", "超时"),
            (255, "", "Connection timed out", "超时"),
            (255, "", "Host key verification failed.", "指纹"),
            (0, "instance is offline", "", "开机"),
            (255, "", "proxy@jump.example: Permission denied (publickey).", "无法建立"),
        ]:
            with self.subTest(error=error, code=code):
                self.probe.return_value = (code, output, error)
                with self.assertRaisesRegex(config.Failure, hint):
                    terminal.open_terminal(self.item, "powershell")
                self.spawn.assert_not_called()

    def test_target_requiring_interactive_auth_gets_a_terminal(self):
        self.probe.return_value = (255, "", f"{self.item.target}: Permission denied (publickey,password).\r\n")
        self.assertIs(terminal.open_terminal(self.item, "cmd"), False)
        self.spawn.assert_called_once()

    def test_fallback_creates_selected_console_without_redirecting_its_streams(self):
        for shell in ("cmd", "powershell"):
            for wt_result in ("missing", "unlaunchable", "rejected"):
                with self.subTest(shell=shell, wt=wt_result):
                    self.wt.return_value = None if wt_result == "missing" else "wt.exe"
                    self.spawn.side_effect = ([OSError("alias disabled"), Mock()] if wt_result == "unlaunchable"
                                              else None)
                    self.spawn.return_value.wait.return_value = 1
                    terminal.open_terminal(self.item, shell)
                    args, kwargs = self.spawn.call_args
                    self.assertEqual(args[0][0], str(self.system / "cmd.exe" if shell == "cmd" else self.ps))
                    self.assertEqual(kwargs["creationflags"], 0x10)
                    self.assertEqual(set(kwargs), {"cwd", "creationflags"})

    def test_running_dispatcher_does_not_start_a_duplicate_window(self):
        self.spawn.return_value.wait.side_effect = subprocess.TimeoutExpired("wt", 1)
        terminal.open_terminal(self.item, "cmd")
        self.spawn.assert_called_once()

    def test_errors_are_reported_and_invalid_records_never_start(self):
        with self.assertRaises(config.Failure):
            terminal.open_terminal(Instance("bad", "-bad", "gpu.example", 22), "cmd")
        with self.assertRaises(config.Failure):
            terminal.open_terminal(self.item, "bash")
        self.ssh.unlink()
        with self.assertRaisesRegex(config.Failure, "OpenSSH"):
            terminal.open_terminal(self.item, "cmd")
        self.spawn.assert_not_called()
        self.ssh.touch()
        self.wt.return_value = None
        self.spawn.side_effect = OSError("test failure")
        with self.assertRaisesRegex(config.Failure, "无法打开本地终端"):
            terminal.open_terminal(self.item, "powershell")


@unittest.skipUnless(os.name == "nt", "需要 Windows 的原生 Shell")
class NativeArgumentTests(unittest.TestCase):
    def test_mock_native_client_receives_literal_arguments_in_both_shells(self):
        system = Path(os.environ["SystemRoot"]) / "System32"
        ps = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "mock client.py"
            stub.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
            args = ["-i", r"C:\O'Brien %PATH% & !;$(x)\‘测试’ key", "alice@gpu.example"]
            options = terminal._startup_options(sys.executable, [str(stub), *args])
            for command in ([str(ps), *options], [str(system / "cmd.exe"), "/d", "/c", r".\powershell.exe", *options]):
                with self.subTest(shell=command[0]):
                    result = subprocess.run(command, cwd=ps.parent, capture_output=True, check=True,
                                            timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
                    self.assertEqual(json.loads(result.stdout.splitlines()[0]), args)
