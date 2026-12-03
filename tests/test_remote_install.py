"""Exercise overlapping installers offline, including with Git Bash on Windows."""
import os
from pathlib import Path
import shlex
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
class ManagedProxyEnvironmentTests(unittest.TestCase):
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy", "ALL_PROXY")

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        # Keep the real Clash port untouched. Only Bash's /dev/tcp probe is simulated.
        fake_bash = bin_dir / "bash"
        fake_bash.write_bytes(b"""#!/bin/bash
if [ "$1" = -c ]; then
    case "$2" in
        "exec 9<>/dev/tcp/127.0.0.1/"*)
            port="${2##*/}"
            case ":${QA_OPEN_PORTS:-}:" in *":$port:"*) exit 0 ;; *) exit 1 ;; esac ;;
    esac
fi
exec /usr/bin/bash "$@"
""")
        capture = self.home / "capture-env"
        capture.write_bytes(("printf '%s\\n' " + " ".join('"${%s-UNSET}"' % key for key in self.proxy_keys) + "\n").encode())
        fake_codex = bin_dir / "codex"
        fake_codex.write_bytes(b'#!/bin/bash\nif [ "$1" = --version ]; then\n'
                              b'  /usr/bin/bash "$HOME/capture-env" > "$HOME/initialization-env"\n'
                              b'  echo fixture\nelse\n  exec /usr/bin/bash "$HOME/capture-env"\nfi\n')
        for file in (fake_bash, fake_codex):
            file.chmod(0o755)
        self.env = dict(os.environ, USERPROFILE=str(self.home), BASH_ENV="")
        for key in (*self.proxy_keys, "all_proxy", "AUTODL_REQUIRE_PROXY"):
            self.env.pop(key, None)
        self.old_proxy = "http://127.0.0.1:17897"
        # Set these inside Bash: Windows process environments fold key case and
        # cannot faithfully represent different upper/lowercase Linux exports.
        self.inherited = dict.fromkeys(self.proxy_keys[:4], self.old_proxy)
        self.inherited.update(NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
        self.command = [str(BASH), "--noprofile", "--norc", "-c",
                        'export HOME="$PWD" PATH="$PWD/.local/bin:/usr/bin:/bin"; '
                        '. "$HOME/inherited-env"; exec /usr/bin/bash "$@"', "test"]
        # Existing releases did not mark inherited environments. Migrate their owned startup block.
        (self.home / ".bashrc").write_bytes(
            b'# >>> AUTODL MANAGER PROXY >>>\n'
            b'export HTTP_PROXY="http://127.0.0.1:17897"\n'
            b'export HTTPS_PROXY="http://127.0.0.1:17897"\n'
            b'export http_proxy="$HTTP_PROXY"\nexport https_proxy="$HTTPS_PROXY"\n'
            b'# <<< AUTODL MANAGER PROXY <<<\n'
            b'case $- in *i*) ;; *) return ;; esac\n')

    def write_inherited_environment(self):
        (self.home / "inherited-env").write_text(
            "unset " + " ".join(self.proxy_keys) + "\n" +
            "".join(f"export {key}={shlex.quote(value)}\n" for key, value in self.inherited.items()),
            encoding="utf8", newline="\n")

    def initialize(self, port=7897, open_ports=""):
        self.write_inherited_environment()
        result = subprocess.run([*self.command, SCRIPT.as_posix()], cwd=self.home,
                                env=dict(self.env, AUTODL_PROXY_PORT=str(port), QA_OPEN_PORTS=open_ports),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf8", "replace"))
        return dict(zip(self.proxy_keys, (self.home / "initialization-env").read_text().splitlines()))

    def child_environment(self, startup, mode="-c", open_ports=""):
        self.write_inherited_environment()
        result = subprocess.run([*self.command, "--noprofile", "--norc", mode,
                                '. "$HOME/$1"; exec codex app-server', "test", startup], cwd=self.home,
                                env=dict(self.env, QA_OPEN_PORTS=open_ports), capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf8", "replace"))
        return dict(zip(self.proxy_keys, result.stdout.decode().splitlines()))

    def test_17897_to_unavailable_7897_clears_inherited_proxy_in_initializer_and_children(self):
        self.assertEqual(self.initialize(), dict.fromkeys(self.proxy_keys, "UNSET"))
        for startup, mode in ((".bashrc", "-c"), (".bashrc", "-ic"), (".profile", "-c")):
            with self.subTest(startup=startup, mode=mode):
                self.assertEqual(self.child_environment(startup, mode), dict.fromkeys(self.proxy_keys, "UNSET"))
        # A retry must retain the ownership evidence needed by still-open old shells.
        self.assertEqual(self.initialize(), dict.fromkeys(self.proxy_keys, "UNSET"))
        self.assertEqual(self.child_environment(".profile"), dict.fromkeys(self.proxy_keys, "UNSET"))

    def test_17897_to_available_7897_updates_all_codex_child_proxy_variables(self):
        expected = dict.fromkeys(self.proxy_keys[:4], "http://127.0.0.1:7897")
        expected.update(NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1", ALL_PROXY="UNSET")
        self.assertEqual(self.initialize(open_ports="7897"), expected)
        for startup, mode in ((".bashrc", "-c"), (".bashrc", "-ic"), (".profile", "-c")):
            with self.subTest(startup=startup, mode=mode):
                self.assertEqual(self.child_environment(startup, mode, open_ports="7897"), expected)
        self.assertEqual(self.child_environment(".profile"), dict.fromkeys(self.proxy_keys, "UNSET"))

    def test_cleanup_preserves_custom_remote_and_loopback_proxies(self):
        custom = {"HTTP_PROXY": self.old_proxy, "HTTPS_PROXY": "https://user.invalid:8888",
                  "http_proxy": "http://127.0.0.1:17898", "https_proxy": self.old_proxy,
                  "NO_PROXY": "user.invalid", "no_proxy": "localhost,user.invalid",
                  "ALL_PROXY": "socks5://user.invalid:1080"}
        self.inherited.update(custom)
        expected = dict(custom, HTTP_PROXY="UNSET", https_proxy="UNSET")
        self.assertEqual(self.initialize(), expected)
        self.assertEqual(self.child_environment(".bashrc"), expected)
        self.assertEqual(self.child_environment(".profile"), expected)
        # An unmarked proxy at another local port is user configuration, even in a dotfile.
        custom_line = 'export HTTP_PROXY="http://127.0.0.1:17898"\n'
        with (self.home / ".profile").open("a", encoding="utf8", newline="\n") as file:
            file.write(custom_line)
        self.initialize()
        self.assertIn(custom_line, (self.home / ".profile").read_text())
        self.assertEqual(self.child_environment(".profile"), dict(expected, HTTP_PROXY="http://127.0.0.1:17898"))

    def test_multiple_rotations_still_clean_the_original_inherited_port(self):
        self.initialize(open_ports="7897")
        self.initialize(port=17900, open_ports="17900")
        self.assertEqual(self.initialize(), dict.fromkeys(self.proxy_keys, "UNSET"))
        self.assertEqual(self.child_environment(".profile"), dict.fromkeys(self.proxy_keys, "UNSET"))

    def test_unmarked_previous_port_is_preserved_without_toolkit_ownership(self):
        (self.home / ".bashrc").write_text("# User settings only\n", encoding="utf8")
        expected = dict(self.inherited, ALL_PROXY="UNSET")
        self.assertEqual(self.initialize(), expected)
        self.assertEqual(self.child_environment(".profile"), expected)

    def test_codex_path_block_also_provides_previous_port_ownership(self):
        (self.home / ".bashrc").write_text("", encoding="utf8")
        (self.home / ".profile").write_text(
            '# >>> AUTODL MANAGER CODEX PATH >>>\n'
            "export HTTPS_PROXY='http://127.0.0.1:17897'\n"
            '# <<< AUTODL MANAGER CODEX PATH <<<\n', encoding="utf8", newline="\n")
        self.assertEqual(self.initialize(), dict.fromkeys(self.proxy_keys, "UNSET"))
        self.assertEqual(self.child_environment(".profile"), dict.fromkeys(self.proxy_keys, "UNSET"))


@unittest.skipUnless(BASH and Path(BASH).is_file(), "需要 Bash 或 Git Bash")
class InstallIsolationTests(unittest.TestCase):
    def test_proxy_rotation_reaches_codex_children_after_user_shell_initialization(self):
        with tempfile.TemporaryDirectory() as td, socket.socket() as first, socket.socket() as second:
            home = Path(td)
            codex = home / ".local" / "bin" / "codex"
            codex.parent.mkdir(parents=True)
            codex.write_bytes(b'#!/bin/sh\nif [ "$1" = "--version" ]; then echo fixture; else\n'
                              b'printf "%s\\n" "$HTTP_PROXY" "$http_proxy" "$HTTPS_PROXY" "$https_proxy" "$no_proxy"; fi\n')
            codex.chmod(0o755)
            override = 'export HTTPS_PROXY=http://user.invalid:9 https_proxy=http://user.invalid:9\n'
            (home / ".bash_profile").write_bytes(override.encode())
            (home / ".bashrc").write_bytes(('case $- in *i*) ;; *) return ;; esac\n' + override).encode())
            env = dict(os.environ, USERPROFILE=str(home), BASH_ENV="", AUTODL_REQUIRE_PROXY="1")
            command = [str(BASH), "--noprofile", "--norc", "-c",
                       'export HOME="$PWD" PATH="$PWD/.local/bin:/usr/bin:/bin"; exec bash "$@"', "test"]
            for listener in (first, second):
                listener.bind(("127.0.0.1", 0))
                listener.listen(socket.SOMAXCONN)
                port = listener.getsockname()[1]
                result = subprocess.run([*command, SCRIPT.as_posix()], cwd=home, env=dict(env, AUTODL_PROXY_PORT=str(port)),
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = [f"http://127.0.0.1:{port}"] * 4 + ["localhost,127.0.0.1,::1"]
                # Source the disposable user's files; Git Bash login /etc/profile can otherwise reset HOME.
                for startup, kind in ((".bash_profile", "-c"), (".bashrc", "-c"), (".bashrc", "-ic")):
                    with self.subTest(port=port, file=startup, shell=kind):
                        check = subprocess.run([*command, "--noprofile", "--norc", kind,
                                                '. "$HOME/$1"; exec codex app-server', "test", startup],
                                               cwd=home, env=env, capture_output=True, timeout=15)
                        self.assertEqual(check.returncode, 0, check.stderr)
                        self.assertEqual(check.stdout.decode().splitlines(), expected)
            self.assertIn(override, (home / ".bash_profile").read_text())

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
            self.assertFalse((home / ".bashrc").exists())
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
