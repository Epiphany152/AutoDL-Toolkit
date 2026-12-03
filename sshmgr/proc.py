"""调用 Windows 自带 ssh.exe / ssh-keygen.exe / curl.exe 的辅助函数。"""
import os
import re
import shutil
import subprocess
import threading
import time

from .config import Cancelled, Failure

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TOOLS_MISSING = ("未找到 Windows OpenSSH Client 或 curl.exe。请在 Windows 设置 -> 系统 -> 可选功能中"
                 "安装 OpenSSH Client，然后重新运行。")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def find_tool(name):
    if os.name == "nt":
        return shutil.which(name + ".exe") or shutil.which(name)
    return shutil.which(name)


def tools():
    return {name: find_tool(name) for name in ("ssh", "ssh-keygen", "curl")}


def require_tools():
    found = tools()
    if not all(found.values()):
        raise Failure(TOOLS_MISSING)
    return found


def clean_line(text):
    """去掉终端颜色控制符；对用 \\r 刷新的进度行只保留最后一段。"""
    text = _ANSI.sub("", text)
    if "\r" in text:
        parts = [part for part in text.split("\r") if part.strip()]
        text = parts[-1] if parts else ""
    return text.rstrip()


def _decode(data):
    return data.decode("utf-8", errors="replace") if data else ""


def run(args, timeout=120, *, input_bytes=None):
    """运行本地命令。默认关闭 stdin；可显式通过管道传入数据。"""
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL if input_bytes is None else None,
                              input=input_bytes, capture_output=True,
                              timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return 124, "", f"命令超过 {timeout} 秒未结束，已终止。"
    except OSError as error:
        raise Failure(f"无法启动 {args[0]}：{error}") from None
    return done.returncode, _decode(done.stdout), _decode(done.stderr)


def stream(args, on_line, reporter, timeout):
    """运行命令并逐行回调输出（stderr 合并到 stdout）；支持网页取消与超时。"""
    try:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    except OSError as error:
        raise Failure(f"无法启动 {args[0]}：{error}") from None
    stopped = []

    def watchdog():
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if reporter.cancel_requested:
                stopped.append("cancel")
                process.kill()
                return
            if time.monotonic() > deadline:
                stopped.append("timeout")
                process.kill()
                return
            time.sleep(0.3)

    threading.Thread(target=watchdog, daemon=True).start()
    with process.stdout:
        for raw in iter(process.stdout.readline, b""):
            line = clean_line(_decode(raw))
            if line:
                on_line(line)
    process.wait()
    if "cancel" in stopped:
        raise Cancelled()
    if "timeout" in stopped:
        raise Failure(f"远程命令超过 {timeout // 60} 分钟未结束，已终止。")
    return process.returncode


def ssh_args(instance, batch=True, tty=False, *, accept_new=True):
    """Toolkit 自行指定目标、身份和转发，仍使用 OpenSSH 的标准 known_hosts。"""
    return [
        "-F", "none",
        "-p", str(instance.port),
        "-i", str(instance.identity_path),
        # 如果 -i 指定的文件已丢失，OpenSSH 会忽略它并尝试默认密钥。
        "-o", "IdentityFile=none",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new" if accept_new else "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "BatchMode=yes" if batch else "BatchMode=no",
        "-tt" if tty else "-T",
    ]


def ssh_command(instance, remote_command, *, accept_new=True):
    return [require_tools()["ssh"], *ssh_args(instance, accept_new=accept_new), instance.target, remote_command]


def run_ssh(instance, remote_command, timeout=120):
    return run(ssh_command(instance, remote_command), timeout)


def tail(text, lines=3):
    """取输出最后几行，用于在失败时给出简短诊断。"""
    rows = [row.strip() for row in clean_line_block(text) if row.strip()]
    return "\n".join(rows[-lines:])


def clean_line_block(text):
    return [clean_line(row) for row in (text or "").splitlines()]
