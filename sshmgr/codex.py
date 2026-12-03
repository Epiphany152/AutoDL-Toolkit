"""远程环境初始化（复用 PowerShell 版内嵌的 Bash 脚本）、Codex 登录状态与设备代码登录。"""
import base64
import codecs
import json
import re
import shlex
import time
from pathlib import Path

from .config import Cancelled, Failure
from .keys import connect, paramiko_module
from .proc import clean_line, ssh_command, stream
from .tunnel import ProxyState, proxy_failure_message, test_remote_proxy

REMOTE_INIT = Path(__file__).resolve().parent.parent / "remote_init.sh"
DOWNLOAD_PROGRESS = re.compile(r"^CODEX_PROGRESS (\d+) (\d+)$")


def remote_init_command(instance):
    script = REMOTE_INIT.read_text(encoding="utf-8").replace("\r\n", "\n")
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    environment = f"AUTODL_PROXY_PORT={instance.remote_port} "
    if instance.remote_port != int(instance.proxy_port):
        environment = "AUTODL_REQUIRE_PROXY=1 " + environment
    return f"printf '%s' '{encoded}' | base64 -d | {environment}bash"


def initialize_remote(instance, reporter):
    reporter.step("复核 AutoDL 远程代理健康状态")
    probe = test_remote_proxy(instance)
    if probe.state is not ProxyState.HEALTHY:
        raise Failure("未执行 Codex 初始化：" + proxy_failure_message(probe))
    reporter.ok("远程代理可用，开始检查服务器代理配置与 Codex PATH。")

    def on_line(line):
        match = DOWNLOAD_PROGRESS.match(line)
        if match:
            reporter.progress(int(match.group(1)), int(match.group(2)))
        else:
            reporter.remote(line)

    # 首次安装 Codex 需要下载约 200MB，慢速网络下给足 60 分钟。
    code = stream(ssh_command(instance, remote_init_command(instance)), on_line, reporter, timeout=3600)
    if code != 0:
        raise Failure("远程初始化脚本执行失败。")
    check_desktop(instance, reporter)


def _desktop_probe(instance, reporter, identity=None, owner=None):
    source = Path(__file__).with_name("remote_desktop.py").read_bytes()
    python = "import base64;exec(base64.b64decode('%s'))" % base64.b64encode(source).decode("ascii")
    args = ["python3", "-c", python, str(instance.remote_port)]
    if identity is not None:
        args.extend([identity, owner])
    command = 'export PATH="$HOME/.local/bin:$PATH"; exec ' + shlex.join(args)
    result = {}

    def read_status(line):
        if line.startswith("AUTODL_DESKTOP "):
            try:
                data = json.loads(line.removeprefix("AUTODL_DESKTOP "))
                if isinstance(data, dict):
                    result.update(data)
            except ValueError:
                pass

    try:
        code = stream(ssh_command(instance, "bash -lc " + shlex.quote(command), accept_new=False),
                      read_status, reporter, timeout=405 if identity else 45)
    except Failure:
        return {}
    return result if code == 0 else {}


def check_desktop(instance, reporter):
    port = instance.remote_port
    reporter.step(f"通过 SSH 检查 Codex 账户路由和远端 App Server（代理端口 {port}）")
    result = _desktop_probe(instance, reporter)
    if not result:
        reporter.warn("桌面诊断未返回结果，请检查 SSH、登录 Shell 和远端 Python 3。")
        return
    status = result.get("account_http")
    if type(status) is int and 100 <= status <= 599:
        reporter.info(f"Codex 默认账户路由匿名探测返回 HTTP {status}。账号权限仍需在桌面端验证。")
    else:
        reporter.warn("经当前代理访问 Codex 默认账户路由未取得 HTTP 响应。")
    if result.get("server") == "different":
        reporter.warn(f"桌面控制套接字握手成功，但服务端的代理环境与当前端口 {port} 不一致。")
        identity = result.get("identity")
        owner = result.get("owner")
        if (owner not in ("desktop", "daemon") or not isinstance(identity, str)
                or not re.fullmatch(r"[1-9]\d*:\d+", identity)):
            reporter.warn("无法确认该服务的启动方式，请从原启动入口恢复。")
            return
        action = ("结束当前桌面 App Server，由桌面在重连时重新启动" if owner == "desktop"
                  else "重启当前账号的受管 Codex daemon")
        if not reporter.confirm(f"{action}以使用代理端口 {port}？这可能中断该实例正在运行的 Codex 会话。"):
            return
        reporter.step("复核代理与服务端身份，恢复该实例的桌面连接")
        result = _desktop_probe(instance, reporter, identity, owner)

    state = result.get("server")
    if state == "current":
        reporter.ok(f"App Server 控制套接字握手成功，服务端进程的 HTTPS 代理指向 127.0.0.1:{port}。")
    else:
        messages = {
            "unavailable": "尚未取得 App Server 控制套接字握手。请在桌面连接此实例后复查，或在实例终端运行 codex app-server daemon version 查看原因。",
            "unsupported": "远端 Codex CLI 未识别 daemon 子命令，请核对桌面使用的 CLI 路径和版本。",
            "log_denied": "远端 daemon 报告日志位置存在权限或只读文件系统错误，请核对该账户的日志目录。",
            "access_denied": "远端 daemon 报告权限或只读文件系统错误，请在实例终端确认具体路径。",
            "unknown": "App Server 握手成功，当前系统无法核实套接字服务进程的代理环境。",
            "changed": "确认期间服务端身份或环境已变化，已跳过重启。",
            "proxy_lost": "当前代理已无法通过网页健康检查，已跳过重启。",
            "restart_failed": "受管服务重启未返回成功。请检查该账户的 daemon 日志和日志目录写权限。",
            "signal_unavailable": "系统未能通过进程句柄通知桌面服务退出。请从原启动入口恢复。",
            "shell_mismatch": "新的登录 Shell 仍未取得当前代理环境。请检查 Shell 启动文件，现有桌面服务继续运行。",
            "reconnect_desktop": "已向该桌面服务请求退出。请在 Codex 桌面重新连接该主机，待工作区打开后再点 Toolkit 的「连接」复查新进程。",
        }
        reporter.warn(messages.get(state, "未能验证重启后的 App Server 代理环境，请查看远端 daemon 日志。"))


def device_code_login(instance, reporter, timeout=1200):
    """在服务器上运行 codex login --device-auth（分配伪终端），把输出实时显示到网页。

    输出里有一次性验证码，按 secret 级别处理：只显示在页面上，不写入会话日志。
    """
    reporter.step("启动 Codex 设备代码登录")
    reporter.warn("接下来会显示一次性设备验证码。请在浏览器中打开链接完成授权，不要把验证码发给任何人。")
    reporter.info("设备代码登录的输出只显示在本页面，不写入会话日志。")
    port = instance.remote_port
    probe = test_remote_proxy(instance)
    if probe.state is not ProxyState.HEALTHY:
        raise Failure("无法安全启动 Codex 设备代码登录：" + proxy_failure_message(probe))
    command = (f"if ! bash -c 'exec 9<>/dev/tcp/127.0.0.1/{port}' >/dev/null 2>&1; then "
               "echo '[ERROR] AutoDL 代理端口不可用，请重新连接 SSH 隧道。'; exit 23; fi; "
               f"export HTTP_PROXY='http://127.0.0.1:{port}'; export HTTPS_PROXY='http://127.0.0.1:{port}'; "
               'export http_proxy="$HTTP_PROXY"; export https_proxy="$HTTPS_PROXY"; '
               'export PATH="$HOME/.local/bin:$PATH"; codex -c \'model_provider="openai"\' login --device-auth')
    paramiko = paramiko_module()
    try:
        client = connect(instance)
    except paramiko.AuthenticationException:
        raise Failure("私钥认证失败，无法启动设备代码登录（如果私钥设置了口令，网页版无法使用）。") from None

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending, last_data = "", time.monotonic()

    def flush(text):
        line = clean_line(text)
        if line.strip():
            reporter.secret(line)

    try:
        channel = client.get_transport().open_session()
        channel.get_pty(term="xterm", width=160, height=40)
        channel.exec_command(command)
        deadline = time.monotonic() + timeout
        while True:
            if reporter.cancel_requested:
                raise Cancelled()
            if time.monotonic() > deadline:
                raise Failure(f"设备代码登录等待超过 {timeout // 60} 分钟，已停止。")
            if channel.recv_ready():
                data = channel.recv(4096)
                if not data:
                    break
                pending += decoder.decode(data)
                *lines, pending = re.split(r"\r?\n", pending)
                for line in lines:
                    flush(line)
                last_data = time.monotonic()
                continue
            if channel.exit_status_ready():
                break
            if pending and time.monotonic() - last_data > 1.0:
                # 没有换行的提示（例如等待授权）也要及时显示出来。
                flush(pending)
                pending = ""
            time.sleep(0.2)
        while channel.recv_ready():
            pending += decoder.decode(channel.recv(4096))
        pending += decoder.decode(b"", final=True)
        for line in re.split(r"\r?\n", pending):
            flush(line)
        exit_code = channel.recv_exit_status()
    finally:
        client.close()

    if exit_code != 0:
        reporter.warn("设备代码登录命令已退出，请检查上方提示。")
    else:
        reporter.ok("设备代码登录流程已结束。")
    return exit_code == 0
