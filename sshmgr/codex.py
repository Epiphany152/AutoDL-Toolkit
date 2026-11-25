"""远程环境初始化（复用 PowerShell 版内嵌的 Bash 脚本）、Codex 登录状态与设备代码登录。"""
import base64
import codecs
import re
import shlex
import time
from pathlib import Path

from .config import Cancelled, Failure
from .keys import connect, paramiko_module
from .proc import clean_line, run_ssh, ssh_command, stream
from .tunnel import ProxyState, proxy_failure_message, test_remote_proxy

REMOTE_INIT = Path(__file__).resolve().parent.parent / "remote_init.sh"
LOGGED_IN = re.compile(r"Logged in using ChatGPT", re.I)
DOWNLOAD_PROGRESS = re.compile(r"^CODEX_PROGRESS (\d+) (\d+)$")


def remote_init_command(instance):
    script = REMOTE_INIT.read_text(encoding="utf-8").replace("\r\n", "\n")
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    # 每个实例可以有自己的代理端口和工作目录；通过环境变量传给脚本，
    # 而不是让脚本始终使用默认值。
    environment = (f"AUTODL_PROXY_PORT={int(instance.proxy_port)} "
                   f"AUTODL_WORK_DIR={shlex.quote(str(instance.work_dir))} ")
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


def test_codex_auth(instance, reporter):
    reporter.step("检查 ChatGPT 账号认证状态")
    code, out, err = run_ssh(instance, 'export PATH="$HOME/.local/bin:$PATH"; codex login status 2>&1', timeout=60)
    text = (out + err).strip()
    if LOGGED_IN.search(text):
        reporter.ok("Codex 已使用 ChatGPT 账号登录。")
        return True
    reporter.warn("尚未检测到有效的 ChatGPT 登录状态。")
    if text:
        reporter.detail(text)
    return False


def device_code_login(instance, reporter, timeout=1200):
    """在服务器上运行 codex login --device-auth（分配伪终端），把输出实时显示到网页。

    输出里有一次性验证码，按 secret 级别处理：只显示在页面上，不写入会话日志。
    """
    reporter.step("启动 Codex 设备代码登录")
    reporter.warn("接下来会显示一次性设备验证码。请在浏览器中打开链接完成授权，不要把验证码发给任何人。")
    reporter.info("设备代码登录的输出只显示在本页面，不写入会话日志。")
    port = int(instance.proxy_port)
    probe = test_remote_proxy(instance)
    if probe.state is not ProxyState.HEALTHY:
        raise Failure("无法安全启动 Codex 设备代码登录：" + proxy_failure_message(probe))
    command = (f"if ! bash -c 'exec 9<>/dev/tcp/127.0.0.1/{port}' >/dev/null 2>&1; then "
               "echo '[ERROR] AutoDL 代理端口不可用，请重新连接 SSH 隧道。'; exit 23; fi; "
               f"export HTTP_PROXY='http://127.0.0.1:{port}'; export HTTPS_PROXY='http://127.0.0.1:{port}'; "
               'export http_proxy="$HTTP_PROXY"; export https_proxy="$HTTPS_PROXY"; '
               'export PATH="$HOME/.local/bin:$PATH"; codex login --device-auth')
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
