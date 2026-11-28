"""在独立的本地控制台中打开已保存实例的交互式 SSH 会话。"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .config import Failure
from .proc import NO_WINDOW, find_tool, run, ssh_args, tail


def instance_id(instance):
    # 旧记录没有 ID。名称区分同地址记录，用户名或地址变更会让旧卡片失效。
    identity = [instance.name, instance.user, instance.host, int(instance.port)]
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def _startup_options(executable, args):
    # 以 JSON 传递参数边界；ASCII JSON 同时避开 PowerShell 的 Unicode 智能引号。
    # CMD 和 wt 只解析固定开关和一个 Base64 参数，私钥路径不进入它们的命令语法。
    literal = json.dumps({"exe": str(executable), "args": args}, ensure_ascii=True).replace("'", "''")
    script = (f"$launch = ConvertFrom-Json '{literal}'\n"
              '$sshArgs = $launch.args\n& $launch.exe @sshArgs\nWrite-Host "SSH 退出码：$LASTEXITCODE"')
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return ["-NoLogo", "-NoProfile", "-EncodedCommand", encoded]


def _check_connection(ssh, instance, destination):
    """按同一目标和指纹策略探测；交互认证留给可见终端。"""
    marker = "AUTODL_TERMINAL_READY"
    code, out, err = run([str(ssh), *ssh_args(instance), *destination, f"printf '{marker}\\n'"], timeout=10)
    if code == 0 and marker in out.splitlines():
        return True
    # BatchMode 会跳过密码和私钥口令提示。此时只能确认 SSH 服务已响应。
    if code == 255 and re.search(rf"^{re.escape(instance.target)}: Permission denied \([^\n]+\)\.?\s*$",
                                 err, re.MULTILINE | re.IGNORECASE):
        return False
    target = f"{instance.host}:{instance.port}"
    if code == 124 or "timed out" in err.lower():
        raise Failure(f"连接 {target} 超时，请确认实例已开机并检查网络。")
    if "host key verification failed" in err.lower() or "REMOTE HOST IDENTIFICATION HAS CHANGED" in err:
        raise Failure(f"{target} 的 SSH 主机密钥验证失败，请核对服务器指纹。")
    reason = tail(err or out) or "远端未返回 SSH 就绪标记"
    raise Failure(f"无法建立到 {target} 的 SSH 会话，请检查实例是否开机及 SSH 端口。{reason}")


def open_terminal(instance, shell):
    if sys.platform != "win32":
        raise Failure("本地终端需要在 Windows 上运行 AutoDL Toolkit。")
    instance.validate()
    system = Path(os.environ["SystemRoot"]) / "System32"
    ssh = system / "OpenSSH" / "ssh.exe"
    powershell = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not ssh.is_file():
        raise Failure("未找到 Windows OpenSSH Client，请在 Windows 可选功能中安装。")
    if not powershell.is_file():
        raise Failure("未找到 Windows PowerShell，无法启动本地终端。")

    destination = ["-o", f"HostName={instance.host}", "-o", "ClearAllForwardings=yes", instance.target]
    args = [*ssh_args(instance, batch=False, tty=True), *destination]
    options = _startup_options(ssh, args)
    if shell == "powershell":
        command = [str(powershell), "-NoExit", *options]
        directory = Path.home()
    elif shell == "cmd":
        # 显式从系统 PowerShell 目录调用一次参数分派器。SSH 退出后回到同一个 CMD。
        command = [str(system / "cmd.exe"), "/d", "/k", r".\powershell.exe", *options]
        directory = powershell.parent
    else:
        raise Failure("不支持的终端类型。")

    key_verified = _check_connection(ssh, instance, destination)
    wt = find_tool("wt")
    if wt:
        try:
            dispatcher = subprocess.Popen(
                [wt, "-w", "0", "new-tab", "-d", ".", *command], cwd=directory, creationflags=NO_WINDOW)
            if dispatcher.wait(timeout=1) == 0:
                return key_verified
        except subprocess.TimeoutExpired:
            return key_verified  # 部分版本会保持运行；此时不能再打开第二个窗口。
        except OSError:
            pass  # WindowsApps 的执行别名可能存在但无法启动。
    try:
        subprocess.Popen(command, cwd=directory, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10))
    except OSError as error:
        raise Failure(f"无法打开本地终端：{error}") from None
    return key_verified
