"""通过 SSH 在 Linux 实例上检查当前用户的 Codex 桌面服务。"""
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from urllib.request import proxy_bypass_environment


PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
ACCOUNT_ROUTE = "https://chatgpt.com/backend-api/wham/accounts/check"
PROC = Path("/proc")


def http_status(url, proxy):
    # -q 必须是第一个参数。诊断不使用用户 .curlrc 中的认证头，也不输出响应正文。
    try:
        status = subprocess.check_output(
            ["curl", "-q", "-s", "--max-time", "8", "--noproxy", "", "--proxy", proxy,
             "-o", os.devnull, "-w", "%{http_code}", url],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        code = int(status)
        return code if 100 <= code <= 599 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def daemon(action, env, timeout):
    result = subprocess.check_output(["codex", "app-server", "daemon", action], env=env, timeout=timeout,
                                     stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return json.loads(result)


def daemon_error(error, fallback):
    # stderr may contain local paths or account information. Return only a category.
    diagnostic = (error.stderr or b"").lower()
    if b"unrecognized subcommand" in diagnostic:
        return "unsupported"
    if b"permission denied" in diagnostic or b"read-only file system" in diagnostic:
        if any(marker in diagnostic for marker in (b"log directory", b"log_dir", b"open stderr log")):
            return "log_denied"
        return "access_denied"
    return fallback


def socket_peer(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(path)
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, _ = struct.unpack("3i", credentials)
        if uid != os.geteuid() or pid <= 0:
            raise ValueError("socket owner")
        return pid


def registered_pid(pid):
    directory = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "app-server-daemon"
    recorded = set()
    for name in ("daemon.pid", "app-server.pid"):
        try:
            recorded.add(json.loads((directory / name).read_bytes())["pid"])
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return recorded == {pid}


def desktop_server(info, proc, args):
    # Desktop bootstrap launches its own listener and redirects both streams to this log.
    # Its socket also answers "daemon version", but "daemon restart" does not own it.
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    control = home / "app-server-control"
    cli = shutil.which("codex")
    return (info.get("backend") is None and cli and (proc / "exe").samefile(cli)
            and Path(info["socketPath"]) == control / "app-server-control.sock"
            and (control / "app-server-startup.lock").is_file()
            and any(args[i:i + 2] == [b"--listen", b"unix://"] for i in range(len(args) - 1))
            and all((proc / "fd" / fd).samefile(control / "app-server.log") for fd in ("1", "2")))


def signal_peer(fd, signum):
    # An open /proc/PID directory is a Linux pidfd for pidfd_send_signal. It
    # continues to refer to the original process even if the numeric PID is reused.
    if hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(fd, signum)
        return
    # Some AutoDL Conda builds lack the Python/glibc wrapper even on a recent kernel.
    import ctypes
    if sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64") or struct.calcsize("P") != 8:
        raise OSError("pidfd unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(424, fd, signum, ctypes.c_void_p(), 0) != 0:  # Linux LP64 __NR_pidfd_send_signal
        raise OSError(ctypes.get_errno(), "pidfd_send_signal")


def uses_https_proxy(env, proxy):
    values = {env[key] for key in ("HTTPS_PROXY", "https_proxy") if env.get(key)}
    if not values:
        values = {env[key] for key in ("ALL_PROXY", "all_proxy") if env.get(key)}
    bypass = any(proxy_bypass_environment("chatgpt.com", {"no": env.get(key, "")}) for key in ("NO_PROXY", "no_proxy"))
    return values == {proxy} and not bypass


def server_state(proxy):
    try:
        # version 通过当前 CODEX_HOME 的控制套接字执行 initialize 握手。
        info = daemon("version", os.environ, 10)
        if not isinstance(info, dict) or info.get("status") != "running" or not info.get("appServerVersion"):
            return {"server": "unavailable"}
    except subprocess.CalledProcessError as error:
        return {"server": daemon_error(error, "unavailable")}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"server": "unavailable"}
    try:
        pid = socket_peer(info["socketPath"])
        proc = PROC / str(pid)
        start = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()[19]
        args = (proc / "cmdline").read_bytes().split(b"\0")
        if b"app-server" not in args or b"proxy" in args or b"daemon" in args:
            return {"server": "unknown"}
        raw = os.fsdecode((proc / "environ").read_bytes())
        env = dict(item.split("=", 1) for item in raw.split("\0") if "=" in item)
        if not start.isdigit() or socket_peer(info["socketPath"]) != pid:
            return {"server": "unknown"}
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError):
        return {"server": "unknown"}
    state = {"server": "current" if uses_https_proxy(env, proxy) else "different"}
    try:
        if info.get("backend") == "pid" and registered_pid(pid) and (proc / "exe").samefile(info["managedCodexPath"]):
            state.update(owner="daemon", identity=f"{pid}:{int(start)}")
        elif desktop_server(info, proc, args):
            state.update(owner="desktop", identity=f"{pid}:{int(start)}")
    except (KeyError, OSError, TypeError):
        pass  # The proxy check remains valid when optional ownership evidence is unavailable.
    return state


def diagnose(port, expected_identity=None, owner=None):
    if not 1 <= port <= 65535:
        raise ValueError("port")
    proxy = f"http://127.0.0.1:{port}"
    if not expected_identity:
        return {**server_state(proxy), "account_http": http_status(ACCOUNT_ROUTE, proxy)}
    # 用户确认可能耗时。重启前再次检查当前隧道和正在处理桌面通信的进程。
    if http_status("https://chatgpt.com", proxy) != 200:
        return {"server": "proxy_lost"}
    before = server_state(proxy)
    if before.get("identity") != expected_identity or before["server"] != "different" or before.get("owner") != owner:
        return {"server": "changed"}
    if owner == "desktop":
        if not uses_https_proxy(os.environ, proxy):
            return {"server": "shell_mismatch"}
        pid = expected_identity.split(":")[0]
        try:
            fd = os.open(PROC / pid, os.O_RDONLY)
            try:
                # Pin the process first, then verify that desktop still talks to that same listener.
                if server_state(proxy) != before:
                    return {"server": "changed"}
                signal_peer(fd, signal.SIGTERM)
            finally:
                os.close(fd)
        except (AttributeError, OSError):
            return {"server": "signal_unavailable"}
        # Desktop owns the startup lock and launch flags. Let its bootstrap
        # create the replacement in the freshly configured login environment.
        for _ in range(3):
            time.sleep(1)
            after = server_state(proxy)
            if after.get("identity") != expected_identity and after["server"] == "current":
                return after
        return {"server": "reconnect_desktop"}
    if owner != "daemon":
        return {"server": "changed"}
    env = dict(os.environ, **dict.fromkeys(PROXY_KEYS, proxy),
               NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
    try:
        daemon("restart", env, 365)
    except subprocess.CalledProcessError as error:
        return {"server": daemon_error(error, "restart_failed")}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"server": "restart_failed"}
    return server_state(proxy)


if __name__ == "__main__":
    print("AUTODL_DESKTOP " + json.dumps(diagnose(int(sys.argv[1]), *sys.argv[2:])))
