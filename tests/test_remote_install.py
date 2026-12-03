"""Exercise overlapping installers offline, including with Git Bash on Windows."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "remote_init.sh"
if os.name == "nt":
    git = shutil.which("git")
    BASH = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
else:
    BASH = shutil.which("bash")


@unittest.skipUnless(BASH and Path(BASH).is_file(), "需要 Bash 或 Git Bash")
class InstallIsolationTests(unittest.TestCase):
    def test_lost_alternate_port_stops_before_codex_can_inherit_the_old_proxy(self):
        with tempfile.TemporaryDirectory() as td, socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))  # Keep this test port unavailable for listening.
            home = Path(td)
            codex = home / ".local" / "bin" / "codex"
            codex.parent.mkdir(parents=True)
            codex.write_bytes(b'#!/bin/sh\ntouch "$HOME/invoked"\necho fixture\n')
            codex.chmod(0o755)
            env = dict(os.environ, USERPROFILE=str(home), AUTODL_PROXY_PORT=str(reserved.getsockname()[1]),
                       BASH_ENV="")
            env.pop("AUTODL_REQUIRE_PROXY", None)
            command = [str(BASH), "--noprofile", "--norc", "-c",
                       'export HOME="$PWD" PATH="$PWD/.local/bin:/usr/bin:/bin"; '
                       'export http_proxy=http://127.0.0.1:7897; export HTTPS_PROXY="$http_proxy"; exec bash "$1"',
                       "test", SCRIPT.as_posix()]
            result = subprocess.run(command, env=dict(env, AUTODL_REQUIRE_PROXY="1"), cwd=home,
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertFalse((home / "invoked").exists())
            standalone = subprocess.run(command, env=env, cwd=home, capture_output=True, timeout=30)
            self.assertEqual(standalone.returncode, 0, standalone.stderr)
            self.assertTrue((home / "invoked").is_file())

    def test_concurrent_installers_keep_private_files_and_clean_up_on_error(self):
        def bash_path(path):
            if os.name == "nt":
                return "/" + path.drive[0].lower() + path.as_posix()[2:]
            return str(path)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home, temp, bin_dir = base / "home", base / "tmp", base / "fixture bin"
            for directory in (home, temp, bin_dir):
                directory.mkdir()
            (home / ".bashrc.new").write_text("personal", encoding="utf8")
            curl = bin_dir / "curl"
            curl.write_text('#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\n'
                            'cp "$QA_DIR/fixture-installer" "$2"\n', encoding="utf8", newline="\n")
            curl.chmod(0o755)
            (base / "fixture-installer").write_text(
                'set -eu\nprintf "%s\\n" "$0" "$(command -v curl)" > "$QA_DIR/$QA_RUN.ready"\n'
                'while [ ! -f "$QA_DIR/$QA_RUN.go" ]; do sleep 0.05; done\n'
                'test -f "$0" && test -x "$(command -v curl)" || exit 35\n'
                'if [ "$QA_RUN" = second ]; then exit 37; fi\n'
                'mkdir -p "$HOME/.local/bin"\nprintf "#!/bin/sh\\necho fixture\\n" > "$HOME/.local/bin/codex"\n'
                'chmod +x "$HOME/.local/bin/codex"\n', encoding="utf8", newline="\n")
            processes = {}
            for name in ("first", "second"):
                env = dict(os.environ, HOME=bash_path(home), USERPROFILE=str(home), QA_DIR=bash_path(base),
                           QA_RUN=name, TMPDIR=bash_path(temp), AUTODL_PROXY_PORT="1", BASH_ENV="")
                processes[name] = subprocess.Popen(
                    [str(BASH), "--noprofile", "--norc", "-c",
                     'export PATH="$1:/usr/bin:/bin"; exec bash "$2"', "test", bash_path(bin_dir), bash_path(SCRIPT)],
                    env=env, cwd=base, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 25
                for name, process in processes.items():
                    while not (base / (name + ".ready")).exists():
                        if process.poll() is not None:
                            self.fail(process.communicate()[0].decode("utf8", "replace"))
                        self.assertLess(time.monotonic(), deadline, name)
                        time.sleep(0.05)
                first, second = ((base / (name + ".ready")).read_text(encoding="utf8").splitlines()
                                 for name in processes)
                self.assertNotEqual(first[0], second[0])
                self.assertNotEqual(first[1], second[1])
                for name, expected in (("first", 0), ("second", 37)):
                    (base / (name + ".go")).touch()
                    output = processes[name].communicate(timeout=25)[0]
                    self.assertEqual(processes[name].returncode, expected, output.decode("utf8", "replace"))
                self.assertEqual(list(temp.glob("autodl-codex.*")), [])
                self.assertEqual((home / ".bashrc.new").read_text(encoding="utf8"), "personal")
            finally:
                for name in processes:
                    (base / (name + ".go")).touch()
                for process in processes.values():
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
