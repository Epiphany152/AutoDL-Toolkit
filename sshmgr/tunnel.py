"""本地 Clash 检查、远程代理探测，以及后台 SSH 反向隧道的启动、停止和状态。"""
import os
import re
import subprocess
import time
from dataclasses import dataclass
from enum import Enum

from . import config as cfg
from .config import Failure
from .identity import key_path
from .proc import require_tools, run, run_ssh, tail
from .store import safe_name

# 从启动隧道到远程代理可用的总时间预算（秒）。单次探测另有上限，
# 避免 10 次「等待 + 45 秒探测」把启动拖到近 8 分钟。
READY_TIMEOUT = 90
# 端口释放与启动后的健康检查分别计时，探测和 sleep 都计入各预算。
PORT_RELEASE_TIMEOUT = 30

_PROXY_BEGIN = "AUTODL_PROXY_PROBE_BEGIN"
_PROXY_METRICS = "AUTODL_PROXY_PROBE_METRICS"
_PROXY_END = "AUTODL_PROXY_PROBE_END"
_PROXY_VERSION = "AUTODL_PROXY_PROBE_VERSION"
_PORT_MARKER = "AUTODL_PORT_PROBE"
_PROXY_BEGIN_RE = re.compile(rf"(?m)^{_PROXY_BEGIN}$")
_PROXY_END_RE = re.compile(rf"(?m)^{_PROXY_END} (\d+)$")
_PROXY_METRICS_RE = re.compile(rf"(?m)^{_PROXY_METRICS} (\S+) (\S+) (\S+) (\S+)$")
_PROXY_VERSION_RE = re.compile(rf"(?m)^{_PROXY_VERSION}(?: (.*))?$")
_PORT_EXIT_RE = re.compile(rf"(?m)^{_PORT_MARKER} (\d+)$")
_DECIMAL_RE = re.compile(r"\d+(?:\.\d+)?")


class ProxyState(str, Enum):
    HEALTHY = "HEALTHY"
    UPSTREAM_HTTP_ERROR = "UPSTREAM_HTTP_ERROR"
    PROXY_CONNECT_REJECTED = "PROXY_CONNECT_REJECTED"
    UPSTREAM_REQUEST_FAILED = "UPSTREAM_REQUEST_FAILED"
    PROXY_ENDPOINT_UNREACHABLE = "PROXY_ENDPOINT_UNREACHABLE"
    SSH_FAILED = "SSH_FAILED"
    SSH_TIMEOUT = "SSH_TIMEOUT"
    UNKNOWN = "UNKNOWN"


class PortState(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


class _ExplicitProbe:
    def __bool__(self):
        raise TypeError("探测结果不能作隐式布尔判断，必须显式比较 result.state。")


@dataclass(frozen=True)
class ProxyProbe(_ExplicitProbe):
    state: ProxyState
    http_status: str | None = None
    detail: str = ""
    curl_code: int | None = None
    http_connect: str | None = None
    time_connect: float | None = None
    time_appconnect: float | None = None
    stderr_summary: str = ""
    curl_version: str = ""


@dataclass(frozen=True)
class PortProbe(_ExplicitProbe):
    state: PortState
    detail: str = ""


def _probe_detail(out, err):
    return tail((out or "") + ("\n" + err if err else ""), lines=5)


def proxy_failure_message(probe):
    """把结构化探测结果转成给用户的诊断，不把 SSH/HTTP 错误说成代理断开。"""
    if probe.state is ProxyState.UPSTREAM_HTTP_ERROR:
        message = f"远程请求已完成，但目标网站返回 HTTP {probe.http_status or '未知'}；这不等同于代理或隧道故障。"
    elif probe.state is ProxyState.PROXY_CONNECT_REJECTED:
        message = (f"代理已明确拒绝 CONNECT（HTTP {probe.http_connect or '未知'}）；"
                   "代理已经作出响应，不能据此认定 SSH 隧道损坏。")
    elif probe.state is ProxyState.UPSTREAM_REQUEST_FAILED:
        message = "代理 CONNECT 已建立或 TLS 已完成，但后续目标请求失败；不应停止原有隧道。"
    elif probe.state is ProxyState.PROXY_ENDPOINT_UNREACHABLE:
        message = "curl 明确报告无法连接远程代理端点；还需独立确认远程端口 CLOSED 后才能恢复。"
    elif probe.state is ProxyState.SSH_FAILED:
        message = "SSH 连接或远程命令建立失败，无法确认远程代理状态。"
    elif probe.state is ProxyState.SSH_TIMEOUT:
        message = "本地 SSH 健康检查超时，无法确认远程代理状态。"
    elif probe.state is ProxyState.UNKNOWN:
        message = "远程命令未完整结束或输出无法验证，无法可靠判断远程代理状态。"
    else:
        message = "远程代理未通过健康检查。"
    return message + (f" 详情：{probe.detail}" if probe.detail else "")


def test_local_clash(reporter, port=None):
    port = int(port or cfg.PROXY_PORT)
    reporter.step(f"检查 Clash Verge 本地代理 127.0.0.1:{port}")
    code, out, err = run([require_tools()["curl"], "-sS", "-o", os.devnull, "-w", "%{http_code}",
                          "--connect-timeout", "8", "--max-time", "15",
                          "--proxy", f"http://127.0.0.1:{port}", "https://chatgpt.com"], timeout=30)
    status = out.strip()
    if code != 0 or status != "200":
        raise Failure(f"本地 Clash 代理未通过 ChatGPT 健康检查（HTTP {status or '未知'}）。"
                      f"请打开 Clash Verge，并确认 HTTP/Mixed 端口为 {port}。"
                      f"详情：{(out + ' ' + err).strip()}")
    reporter.ok(f"Clash 代理可用，ChatGPT HTTP 状态码：{status}。")


def test_remote_proxy(instance, timeout=45):
    """返回包含 SSH 完整性、curl 退出码及分阶段指标的显式探测结果。"""
    command = (
        f"printf '%s ' '{_PROXY_VERSION}'; curl --version 2>/dev/null | head -n 1; "
        f"printf '%s\\n' '{_PROXY_BEGIN}'; "
        f"curl -sS -o /dev/null -w '\\n{_PROXY_METRICS} %{{http_code}} %{{http_connect}} "
        "%{time_connect} %{time_appconnect}\\n' --connect-timeout 5 --max-time 10 "
        f"--proxy http://127.0.0.1:{int(instance.proxy_port)} https://chatgpt.com; "
        "curl_status=$?; "
        f"printf '%s %s\\n' '{_PROXY_END}' \"$curl_status\""
    )
    try:
        ssh_code, out, err = run_ssh(instance, command, timeout=timeout)
    except Failure as error:
        return ProxyProbe(ProxyState.SSH_FAILED, detail=str(error))
    detail = _probe_detail(out, err)
    version_match = _PROXY_VERSION_RE.search(out or "")
    curl_version = (version_match.group(1) or "") if version_match else ""
    stderr_summary = tail(err or "", lines=3)
    if ssh_code == 124:
        return ProxyProbe(ProxyState.SSH_TIMEOUT, detail=detail,
                           stderr_summary=stderr_summary, curl_version=curl_version)

    # 没有开始标记不能证明远程命令已执行；开始后没有结束标记则输出不完整。
    started = _PROXY_BEGIN_RE.search(out or "") is not None
    ended = _PROXY_END_RE.search(out or "")
    if not started:
        state = ProxyState.UNKNOWN if ssh_code == 0 else ProxyState.SSH_FAILED
        return ProxyProbe(state, detail=detail or f"SSH 退出码：{ssh_code}",
                           stderr_summary=stderr_summary, curl_version=curl_version)
    if ended is None:
        return ProxyProbe(ProxyState.UNKNOWN, detail=detail,
                           stderr_summary=stderr_summary, curl_version=curl_version)

    curl_code = int(ended.group(1))
    http_connect, time_connect, time_appconnect = None, None, None

    def completed(state, http_status=None):
        return ProxyProbe(state, http_status, detail, curl_code=curl_code,
                           http_connect=http_connect, time_connect=time_connect,
                           time_appconnect=time_appconnect, stderr_summary=stderr_summary,
                           curl_version=curl_version)

    # 不支持的 --write-out 变量、字段缺失及非数值输出一律不可用于恢复决策。
    metrics = _PROXY_METRICS_RE.search(out or "")
    if metrics is None:
        return completed(ProxyState.UNKNOWN)
    raw_http, raw_connect, raw_time_connect, raw_time_appconnect = metrics.groups()
    if not re.fullmatch(r"\d{3}", raw_http) or not re.fullmatch(r"\d{3}", raw_connect):
        return completed(ProxyState.UNKNOWN)
    if not _DECIMAL_RE.fullmatch(raw_time_connect) or not _DECIMAL_RE.fullmatch(raw_time_appconnect):
        return completed(ProxyState.UNKNOWN)
    http_status, http_connect = raw_http, raw_connect
    time_connect, time_appconnect = float(raw_time_connect), float(raw_time_appconnect)

    if curl_code == 0 and http_status == "200":
        return completed(ProxyState.HEALTHY, http_status)
    if http_status != "000":
        state = ProxyState.UPSTREAM_HTTP_ERROR if curl_code == 0 else ProxyState.UPSTREAM_REQUEST_FAILED
        return completed(state, http_status)
    if http_connect == "200" or time_appconnect > 0:
        return completed(ProxyState.UPSTREAM_REQUEST_FAILED, http_status)
    if http_connect != "000":
        return completed(ProxyState.PROXY_CONNECT_REJECTED, http_status)
    if curl_code == 0:
        return completed(ProxyState.UNKNOWN, http_status)

    # 恢复候选必须同时具备端点拒绝、指标和 stderr 对象三种证据；端口 CLOSED 另行确认。
    port = int(instance.proxy_port)
    endpoint = re.search(rf"127\.0\.0\.1(?::{port}|\s+port\s+{port})(?!\d)", err or "", re.I)
    connect_error = re.search(r"Failed to connect|Couldn't connect to server|Connection refused", err or "", re.I)
    if (curl_code == 7 and time_connect == 0 and time_appconnect == 0
            and endpoint is not None and connect_error is not None):
        return completed(ProxyState.PROXY_ENDPOINT_UNREACHABLE, http_status)
    return completed(ProxyState.UNKNOWN, http_status)


def remote_port_open(instance, timeout=15):
    """Bash TCP 成功才是 OPEN；只有目标地址 Connection refused 才是 CLOSED。"""
    port = int(instance.proxy_port)
    target = f"/dev/tcp/127.0.0.1/{port}"
    command = (
        f"LC_ALL=C timeout 3 bash -c 'exec 3<>{target}'; "
        "probe_status=$?; "
        f"printf '%s %s\\n' '{_PORT_MARKER}' \"$probe_status\""
    )
    try:
        code, out, err = run_ssh(instance, command, timeout=timeout)
    except Failure as error:
        return PortProbe(PortState.UNKNOWN, str(error))
    detail = _probe_detail(out, err)
    if code == 124:
        detail = (detail + "\n" if detail else "") + "本地 SSH 端口探测超时。"
    if code != 0:
        return PortProbe(PortState.UNKNOWN, detail or f"SSH 退出码：{code}")

    # wrapper 正常结束，才能区分 Bash/timeout 的退出码与 SSH 自身失败。
    matches = list(_PORT_EXIT_RE.finditer(out or ""))
    if len(matches) != 1:
        return PortProbe(PortState.UNKNOWN, detail or "远程端口探测没有返回可验证的结果。")
    probe_status = int(matches[0].group(1))
    if probe_status == 0:
        return PortProbe(PortState.OPEN, detail)
    if probe_status == 124:
        return PortProbe(PortState.UNKNOWN, (detail + "\n" if detail else "") + "远程连接探测超时。")

    # Bash 的其它错误、bash/timeout 缺失及不支持 /dev/tcp 都只能是 UNKNOWN。
    text = (out or "") + "\n" + (err or "")
    if probe_status == 1 and target in text and re.search(r"Connection refused", text, re.I):
        return PortProbe(PortState.CLOSED, detail)
    return PortProbe(PortState.UNKNOWN, detail)


def _paths(instance):
    safe = safe_name(instance)
    return {"pid": cfg.TUNNEL_DIR / f"{safe}.pid", "log": cfg.LOG_DIR / f"tunnel-{safe}.log",
            "stdout": cfg.LOG_DIR / f"tunnel-{safe}.stdout.log", "stderr": cfg.LOG_DIR / f"tunnel-{safe}.stderr.log"}


def _pid_identity(pid_file):
    # 旧 PID 文件只有一行；使用其他密钥时另存文件名，孤儿清理仍须精确核对 -i。
    lines = pid_file.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) not in (1, 2) or not lines[0].strip().isdigit():
        return None
    try:
        identity = key_path(lines[1]) if len(lines) == 2 else cfg.KEY_PATH
    except Failure:
        return None
    return int(lines[0].strip()), identity


def _owned_process(instance):
    """读取 PID 文件；只有进程确实是指向该实例代理端口的 ssh 时才返回 psutil.Process。"""
    import psutil

    pid_file = _paths(instance)["pid"]
    if not pid_file.exists():
        return None
    saved = _pid_identity(pid_file)
    if not saved:
        return None
    try:
        process = psutil.Process(saved[0])
        arguments = process.cmdline()
        command_line = " ".join(arguments).casefold()
        port = int(instance.proxy_port)
        forward_tail = f"{port}:127.0.0.1:{port}".casefold()
        has_forward = any(
            argument.casefold() == "-r" and index + 1 < len(arguments)
            and forward_tail in arguments[index + 1].casefold()
            for index, argument in enumerate(arguments)
        )
        if (process.name().casefold() in ("ssh.exe", "ssh") and instance.target.casefold() in command_line
                and has_forward):
            return process
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None
    return None


def tunnel_status(instance):
    try:
        process = _owned_process(instance)
    except Exception:  # psutil 缺失或无权限时不影响列表显示
        return {"running": None, "pid": None}
    return {"running": process is not None, "pid": process.pid if process else None}


def stop_tunnel(instance, reporter):
    """停止本工具创建的隧道。只终止身份可验证的进程；失败时保留 PID 以便重试。"""
    import psutil

    pid_file = _paths(instance)["pid"]
    if not pid_file.exists():
        return False

    try:
        process = _owned_process(instance)
    except Exception as error:
        reporter.warn(f"无法验证隧道进程身份，未执行终止操作并保留 PID 记录：{error}")
        return False

    if process is None:
        # PID 已过期、格式错误或已被其他进程复用；绝不终止身份不匹配的进程。
        pid_file.unlink(missing_ok=True)
        reporter.info("已清理过期或不匹配的隧道 PID 记录；未终止其他进程。")
        return False

    try:
        process.terminate()
        try:
            process.wait(timeout=5)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        pid_file.unlink(missing_ok=True)
        reporter.ok("已停止该实例之前启动的 SSH 隧道进程。")
        return True
    except psutil.NoSuchProcess:
        pid_file.unlink(missing_ok=True)
        reporter.info("隧道进程已自行退出，已清理过期 PID 记录。")
        return False
    except Exception as error:
        reporter.warn(f"停止 SSH 隧道失败，保留 PID 记录供后续重试：{error}")
        return False


def _details(paths):
    text = ""
    for key in ("log", "stderr"):
        if paths[key].exists():
            text += paths[key].read_text(encoding="utf-8", errors="replace")
    return text.strip()


def _tunnel_failure(port, details):
    """SSH 因远端端口被占用而退出时，给出可操作的提示而不是只抛 ssh 原文。"""
    if "remote port forwarding failed" in details.casefold():
        return Failure(f"远程 {port} 端口已被占用，SSH 无法建立反向转发。"
                       f"请关闭占用该端口的旧 SSH / VS Code / Jupyter 会话，或重启实例后重试。详情：{details}")
    return Failure(f"SSH 隧道进程已退出。详情：{details}")


def _launch(args, paths):
    """后台启动 ssh.exe：独立的隐藏控制台，关闭本服务或启动窗口都不会结束隧道。"""
    options = {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0  # SW_HIDE，对应 PowerShell 的 -WindowStyle Hidden
        options = {"startupinfo": startup,
                   "creationflags": subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        options = {"start_new_session": True}
    with open(paths["stdout"], "wb") as stdout, open(paths["stderr"], "wb") as stderr:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, **options)


def _terminate_child(process):
    """回滚刚启动但未通过健康检查的 SSH 进程；返回是否确认进程已退出。"""
    if process.poll() is not None:
        return True
    try:
        process.terminate()
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            return process.poll() is not None
    except OSError:
        return process.poll() is not None
    return process.poll() is not None


def _open_port_failure(port):
    return Failure(f"远程 {port} 端口持续开放，但代理请求失败；监听者身份未知。"
                   "未启动第二条隧道，也未终止任何远程进程。请检查旧 SSH / VS Code / Jupyter 会话或实例状态后重试。")


def _wait_for_closed_port(instance, reporter, port):
    """仅在明确 CLOSED 时允许启动；OPEN、探测及等待全部纳入同一预算。"""
    deadline = time.monotonic() + PORT_RELEASE_TIMEOUT
    seen_open = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if seen_open:
                raise _open_port_failure(port)
            raise Failure(f"在 {PORT_RELEASE_TIMEOUT} 秒内未能确认远程 {port} 端口 CLOSED，未启动新隧道。")

        probe = remote_port_open(instance, timeout=min(15, remaining))
        if time.monotonic() >= deadline:
            raise Failure(f"远程 {port} 端口释放等待已超过 {PORT_RELEASE_TIMEOUT} 秒；"
                          "最后一次探测结果不再接受，未启动新隧道。")
        if probe.state is PortState.CLOSED:
            if seen_open:
                reporter.ok(f"已明确观察到远程 {port} 端口从 OPEN 转为 CLOSED。")
            return
        if probe.state is PortState.UNKNOWN:
            detail = f" 详情：{probe.detail}" if probe.detail else ""
            raise Failure(f"无法可靠判断远程 {port} 端口状态，未启动新隧道。{detail}")
        if probe.state is not PortState.OPEN:
            raise Failure(f"远程端口探测返回未知状态，未启动新隧道：{probe.state}")

        if not seen_open:
            reporter.warn(f"远程 {port} 端口 OPEN，但代理请求失败；监听者身份未知。"
                          f"将最多等待 {PORT_RELEASE_TIMEOUT} 秒观察其释放，不终止远程进程。")
        seen_open = True
        reporter.check_cancel()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _open_port_failure(port)
        time.sleep(min(1, remaining))


def start_reverse_tunnel(instance, reporter):
    """建立或复用代理，并标明本地是否有对应的受管隧道。"""
    port = int(instance.proxy_port)
    reporter.step(f"检查 AutoDL 端口 {port} 是否已经能通过代理访问 ChatGPT")
    probe = test_remote_proxy(instance)
    if probe.state is ProxyState.HEALTHY:
        reporter.ok("远程代理已经可用，复用现有代理，不重复启动、不终止任何进程。")
        return {True: "managed", False: "external", None: "unknown"}[tunnel_status(instance)["running"]]
    if probe.state is not ProxyState.PROXY_ENDPOINT_UNREACHABLE:
        raise Failure(proxy_failure_message(probe) +
                      " 为避免误伤有效隧道，未停止或清理现有隧道，也未启动新隧道。")

    reporter.warn("curl 明确报告无法连接远程代理端点；先独立确认远程端口 CLOSED，再考虑恢复本地隧道。")
    try:
        _wait_for_closed_port(instance, reporter, port)
    except Failure as error:
        raise Failure(f"{error} 原有本地隧道未被停止或清理。") from None
    stop_tunnel(instance, reporter)
    paths = _paths(instance)
    if paths["pid"].exists():
        raise Failure("之前的 SSH 隧道进程未能安全停止，已取消重复启动。请检查本地隧道日志或重启工具后重试。")

    reporter.step(f"启动 SSH 反向隧道（本地 Clash {port} -> 远程 127.0.0.1:{port}）")
    cfg.LOG_DIR.mkdir(parents=True, exist_ok=True)
    cfg.TUNNEL_DIR.mkdir(parents=True, exist_ok=True)
    args = [require_tools()["ssh"], "-N", "-T", "-i", str(instance.identity_path),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new", "-E", str(paths["log"]),
            "-R", f"127.0.0.1:{port}:127.0.0.1:{port}", "-p", str(instance.port), instance.target]
    try:
        process = _launch(args, paths)
    except OSError as error:
        raise Failure(f"无法启动 SSH 隧道进程：{error}") from None

    ready = False
    temp_pid = paths["pid"].with_suffix(".pid.tmp")
    try:
        # 先记录 PID，确保工具崩溃或用户取消时仍可识别并清理该进程。
        record = str(process.pid)
        if instance.identity_path != cfg.KEY_PATH:
            record += "\n" + instance.key_name
        temp_pid.write_text(record, encoding="utf-8")
        os.replace(temp_pid, paths["pid"])

        time.sleep(2)
        if process.poll() is not None:
            raise _tunnel_failure(port, _details(paths))

        deadline = time.monotonic() + READY_TIMEOUT
        last_probe = None
        for attempt in range(1, 11):
            reporter.check_cancel()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            reporter.detail(f"等待远程代理连通（{attempt}/10）...")
            time.sleep(min(2, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            probe = test_remote_proxy(instance, timeout=min(20, remaining))
            last_probe = probe
            if probe.state is ProxyState.HEALTHY:
                if process.poll() is not None:
                    raise Failure(f"远程代理探测期间 SSH 隧道进程已退出。详情：{_details(paths)}")
                ready = True
                reporter.ok("SSH 反向隧道已建立，AutoDL 可以访问 ChatGPT。")
                return "managed"
            if process.poll() is not None:
                raise _tunnel_failure(port, _details(paths))
            if probe.state is ProxyState.UPSTREAM_HTTP_ERROR:
                raise Failure(proxy_failure_message(probe))

        detail = f" 最后一次探测：{proxy_failure_message(last_probe)}" if last_probe is not None else ""
        raise Failure(f"隧道进程仍在运行，但 {READY_TIMEOUT} 秒内远程代理未通过测试。"
                      f"请检查 Clash 端口、AutoDL 转发设置和日志：{paths['log']}。{detail}")
    finally:
        temp_pid.unlink(missing_ok=True)
        if not ready:
            stopped = _terminate_child(process)
            if stopped:
                paths["pid"].unlink(missing_ok=True)
            else:
                reporter.warn(f"未能确认 SSH 隧道进程已退出，保留 PID 文件以便安全重试：{paths['pid']}")


def _orphan_signature(pid_file):
    """从 PID 文件名还原完整 safe 名称和 SSH 端口（safe_name 末尾固定为 -端口）。"""
    stem = pid_file.name[:-4] if pid_file.name.endswith(".pid") else pid_file.name
    safe, _, port = stem.rpartition("-")
    if not safe or not port.isdigit():
        return None
    return stem, int(port)


def _same_path(value, expected):
    return os.path.normcase(os.path.abspath(value)) == os.path.normcase(os.path.abspath(str(expected)))


def _orphan_process(pid_file):
    """校验没有实例记录的 PID 文件仍指向管理器启动的反向隧道。

    PID 文件名末尾是 SSH 端口，不是代理端口，因此从进程命令行读取 `-p` 和
    `-R`；同时要求 `-i` 是本工具的身份文件、`-E` 是本工具为该实例写的日志，
    避免 PID 被其他 SSH 隧道复用时误杀。
    """
    import psutil

    try:
        saved = _pid_identity(pid_file)
        if not saved:
            return None
        signature = _orphan_signature(pid_file)
        if signature is None:
            return None
        safe, ssh_port = signature
        process = psutil.Process(saved[0])
        arguments = process.cmdline()
        if process.name().casefold() not in ("ssh.exe", "ssh"):
            return None
        if "-N" not in arguments or "-T" not in arguments:
            return None

        def values(flag):
            return [arguments[index + 1] for index, argument in enumerate(arguments)
                    if argument.casefold() == flag and index + 1 < len(arguments)]

        options = {value.casefold() for value in values("-o")}
        if not {"identitiesonly=yes", "batchmode=yes", "exitonforwardfailure=yes"} <= options:
            return None
        if not any(_same_path(value, saved[1]) for value in values("-i")):
            return None
        expected_logs = (cfg.LOG_DIR / f"tunnel-{safe}.log", cfg.APP_ROOT / "logs" / f"tunnel-{safe}.log")
        if not any(_same_path(value, expected) for value in values("-e") for expected in expected_logs):
            return None
        if not any(value.isdigit() and int(value) == ssh_port for value in values("-p")):
            return None
        if not any(re.fullmatch(r"127\.0\.0\.1:\d{1,5}:127\.0\.0\.1:\d{1,5}", value.casefold())
                   for value in values("-r")):
            return None
        if not arguments or not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+", arguments[-1]):
            return None
        return process
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None


def list_orphans(instances):
    """列出 PID 文件仍在、但已经没有实例记录可以管理的隧道。"""
    if not cfg.TUNNEL_DIR.exists():
        return []
    known = {_paths(item)["pid"].name for item in instances}
    orphans = []
    for pid_file in sorted(cfg.TUNNEL_DIR.glob("*.pid")):
        if pid_file.name in known:
            continue
        try:
            process = _orphan_process(pid_file)
        except Exception:
            process = None
        orphans.append({"name": pid_file.name,
                        "pid": process.pid if process is not None else None,
                        "running": process is not None})
    return orphans


def stop_orphans(instances, reporter):
    """停止所有没有实例记录的隧道；无法验证身份的进程只清理过期 PID 文件。"""
    import psutil

    if not cfg.TUNNEL_DIR.exists():
        reporter.info("没有需要停止的孤儿隧道进程。")
        return 0
    known = {_paths(item)["pid"].name for item in instances}
    stopped = 0
    cleaned = 0
    for pid_file in sorted(cfg.TUNNEL_DIR.glob("*.pid")):
        if pid_file.name in known:
            continue
        try:
            process = _orphan_process(pid_file)
        except Exception as error:
            reporter.warn(f"无法验证 {pid_file.name} 的进程身份，已跳过：{error}")
            continue
        if process is None:
            pid_file.unlink(missing_ok=True)
            cleaned += 1
            reporter.info(f"已清理过期或身份不匹配的 PID 记录：{pid_file.name}")
            continue
        try:
            process.terminate()
            try:
                process.wait(timeout=5)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            pid_file.unlink(missing_ok=True)
            stopped += 1
            reporter.ok(f"已停止孤儿隧道进程 {process.pid}（{pid_file.name}）。")
        except psutil.NoSuchProcess:
            pid_file.unlink(missing_ok=True)
            cleaned += 1
        except Exception as error:
            reporter.warn(f"未能停止 {pid_file.name}：{error}")
    if not stopped and not cleaned:
        reporter.info("没有需要停止的孤儿隧道进程。")
    return stopped

