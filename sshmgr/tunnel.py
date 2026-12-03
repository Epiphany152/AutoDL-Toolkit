"""本地 Clash 检查、远程代理探测，以及后台 SSH 反向隧道的启动、停止和状态。"""
import hashlib
import os
import re
import secrets
import subprocess
import time
from dataclasses import dataclass, replace
from enum import Enum
from itertools import chain

from . import config as cfg
from .config import Failure
from .identity import key_path
from .proc import require_tools, run, run_ssh, ssh_args, tail
from .store import load_instances, safe_name

# 从启动隧道到远程代理可用的总时间预算（秒）。单次探测另有上限，
# 避免 10 次「等待 + 45 秒探测」把启动拖到近 8 分钟。
READY_TIMEOUT = 90
# 端口释放与启动后的健康检查分别计时，探测和 sleep 都计入各预算。
PORT_RELEASE_TIMEOUT = 30
# 旧网络留下的监听可以持续数分钟。在远端回环地址上依次检查少量备用端口。
ALTERNATE_REMOTE_PORTS = range(17897, 17901)
DYNAMIC_PORT_ATTEMPTS = 6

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
    PROXY_TIMEOUT = "PROXY_TIMEOUT"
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
    elif probe.state is ProxyState.PROXY_TIMEOUT:
        if probe.time_connect and "proxy connect aborted due to timeout" in probe.stderr_summary.casefold():
            message = "已连到远端代理端口，等待 HTTP CONNECT 响应超时。"
        else:
            message = "远端 curl 代理请求超时，未收到 HTTP CONNECT 响应。"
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
                          "--noproxy", "", "--proxy", f"http://127.0.0.1:{port}", "https://chatgpt.com"], timeout=30)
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
        f"LC_ALL=C curl -sS -o /dev/null -w '\\n{_PROXY_METRICS} %{{http_code}} %{{http_connect}} "
        "%{time_connect} %{time_appconnect}\\n' --connect-timeout 5 --max-time 10 "
        f"--noproxy '' --proxy http://127.0.0.1:{instance.remote_port} https://chatgpt.com; "
        "curl_status=$?; "
        f"printf '%s %s\\n' '{_PROXY_END}' \"$curl_status\""
    )
    try:
        ssh_code, out, err = run_ssh(instance, command, timeout=timeout)
    except Failure as error:
        return ProxyProbe(ProxyState.SSH_FAILED, detail=str(error))
    out = (out or "").replace("\r\n", "\n")
    detail = _probe_detail(out, err)
    version_match = _PROXY_VERSION_RE.search(out)
    curl_version = (version_match.group(1) or "") if version_match else ""
    stderr_summary = tail(err or "", lines=3)
    if ssh_code == 124:
        return ProxyProbe(ProxyState.SSH_TIMEOUT, detail=detail,
                           stderr_summary=stderr_summary, curl_version=curl_version)

    # 没有开始标记不能证明远程命令已执行；开始后没有结束标记则输出不完整。
    started = _PROXY_BEGIN_RE.search(out)
    ended = _PROXY_END_RE.search(out)
    if started is None:
        state = ProxyState.UNKNOWN if ssh_code == 0 else ProxyState.SSH_FAILED
        return ProxyProbe(state, detail=detail or f"SSH 退出码：{ssh_code}",
                           stderr_summary=stderr_summary, curl_version=curl_version)
    if ended is None or ssh_code != 0:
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
    metrics = _PROXY_METRICS_RE.search(out)
    if metrics is None or not (started.end() <= metrics.start() < ended.start()):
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
    if curl_code == 28:
        # 不同 curl 版本在 CONNECT 超时时会给出不同的 TCP 耗时。
        return completed(ProxyState.PROXY_TIMEOUT, http_status)
    if curl_code == 0:
        return completed(ProxyState.UNKNOWN, http_status)

    # 恢复候选必须同时具备端点拒绝、指标和 stderr 对象三种证据；端口 CLOSED 另行确认。
    port = instance.remote_port
    endpoint = re.search(rf"127\.0\.0\.1(?::{port}|\s+port\s+{port})(?!\d)", err or "", re.I)
    connect_error = re.search(r"Failed to connect|Couldn't connect to server|Connection refused", err or "", re.I)
    if (curl_code == 7 and time_connect == 0 and time_appconnect == 0
            and endpoint is not None and connect_error is not None):
        return completed(ProxyState.PROXY_ENDPOINT_UNREACHABLE, http_status)
    return completed(ProxyState.UNKNOWN, http_status)


def remote_port_open(instance, timeout=15):
    """Bash TCP 成功才是 OPEN；只有目标地址 Connection refused 才是 CLOSED。"""
    port = instance.remote_port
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
    out = (out or "").replace("\r\n", "\n")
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


def _endpoint_tag(user, host, ssh_port, proxy_port, remote_port):
    endpoint = f"{user}@{host.casefold()}:{int(ssh_port)}/{int(proxy_port)}"
    if int(remote_port) != int(proxy_port):
        endpoint += f"/remote:{int(remote_port)}"
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:32]


def _paths(instance):
    # 名称区分同地址的实例记录。连接摘要使孤儿清理也能从 SSH 参数核对端点。
    label = hashlib.sha256(instance.name.casefold().encode("utf-8")).hexdigest()[:32]
    endpoint = _endpoint_tag(instance.user, instance.host, instance.port, instance.proxy_port, instance.remote_port)
    stem = f"v2.{label}.{endpoint}-{int(instance.port)}"
    return {"pid": cfg.TUNNEL_DIR / f"{stem}.pid", "log": cfg.LOG_DIR / f"tunnel-{stem}.log",
            "stdout": cfg.LOG_DIR / f"tunnel-{stem}.stdout.log", "stderr": cfg.LOG_DIR / f"tunnel-{stem}.stderr.log"}


def _legacy_pid(instance):
    return cfg.TUNNEL_DIR / f"{safe_name(instance)}.pid"


def _pid_identity(pid_file):
    # 新记录包含进程创建时间；两代格式的最后一行均可保存非默认私钥的文件名。
    lines = pid_file.read_text(encoding="utf-8", errors="replace").splitlines()
    created = None
    try:
        if pid_file.name.startswith("v2."):
            created = float(lines.pop(1))
            if not 0 < created < float("inf"):
                return None
        if len(lines) not in (1, 2) or not re.fullmatch(r"[0-9]+", lines[0].strip()):
            return None
        identity = key_path(lines[1]) if len(lines) == 2 else cfg.KEY_PATH
        return int(lines[0].strip()), identity, created
    except (IndexError, ValueError, Failure):
        return None


def _instance_records(instance):
    """返回当前实例的记录。旧记录须先核对进程才能确定归属。"""
    pid_file = _paths(instance)["pid"]
    if pid_file.is_file():
        yield pid_file, _managed_process(pid_file, instance)
    if instance.remote_port != int(instance.proxy_port):
        return  # 旧版 PID 仅管理本地、远端端口相同的隧道。
    legacy = _legacy_pid(instance)
    if len(legacy.name) > 255 or not legacy.is_file():
        return
    process = _managed_process(legacy, instance)
    if process is None:
        return
    # 如果两个旧名称映射到相同的日志和连接，命令行也无法区分它们。
    for other in load_instances():
        if (other.name.casefold() != instance.name.casefold() and _legacy_pid(other) == legacy
                and other.user == instance.user and other.same_address(instance.host, instance.port)
                and other.proxy_port == instance.proxy_port):
            raise Failure("旧版隧道记录对应多个同地址实例，无法确定进程归属。")
    yield legacy, process


def _owned_process(instance):
    return next((process for _, process in _instance_records(instance) if process is not None), None)


def tunnel_status(instance):
    try:
        process = _owned_process(instance)
    except Exception:  # psutil 缺失或无权限时不影响列表显示
        return {"running": None, "pid": None}
    return {"running": process is not None, "pid": process.pid if process else None}


def stop_tunnel(instance, reporter):
    """停止本工具创建的隧道。只终止身份可验证的进程；失败时保留 PID 以便重试。"""
    try:
        records = list(_instance_records(instance))
    except Exception as error:
        reporter.warn(f"无法验证隧道进程身份，未执行终止操作并保留 PID 记录：{error}")
        return False
    stopped = False
    for pid_file, process in records:
        if _stop_instance_record(pid_file, process, reporter):
            stopped = True
    return stopped and all(not pid_file.exists() for pid_file, _ in records)


def _terminate_verified_process(process):
    import psutil

    process.terminate()
    try:
        process.wait(timeout=5)
    except psutil.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _stop_instance_record(pid_file, process, reporter):
    import psutil

    if process is None:
        try:
            if _orphan_process(pid_file) is not None:
                reporter.warn("此 PID 记录对应另一条受管连接，已保留其隧道和记录。")
                return False
        except Exception as error:
            reporter.warn(f"无法验证隧道进程身份，已保留 PID 记录：{error}")
            return False
        # PID 已过期、格式错误或已被其他进程复用；绝不终止身份不匹配的进程。
        pid_file.unlink(missing_ok=True)
        reporter.info("已清理过期或不匹配的隧道 PID 记录；未终止其他进程。")
        return False

    try:
        _terminate_verified_process(process)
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


def _details(paths, log_start):
    # ssh -E 追加写日志，只有本次启动的输出能用于判定绑定竞争。
    chunks = []
    for key, offset in (("log", log_start), ("stderr", 0)):
        if paths[key].is_file():
            with paths[key].open("rb") as handle:
                handle.seek(offset)
                chunks.append(handle.read().decode("utf-8", errors="replace"))
    return "\n".join(chunks).strip()


class ForwardBindFailure(Failure):
    """SSH 已退出并报告远端转发绑定失败。"""


def _tunnel_failure(port, details):
    """SSH 因远端端口被占用而退出时，给出可操作的提示而不是只抛 ssh 原文。"""
    if re.search(rf"remote port forwarding failed for listen port {port}\b", details, re.I):
        return ForwardBindFailure(f"远程 {port} 端口无法绑定，SSH 无法建立反向转发。"
                                  f"请核对端口是否已被占用，以及服务器是否允许转发。详情：{details}")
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


def _recorded_alternate_ports(instance):
    """找回最近的动态候选，限制连续换网后需要逐个探测的历史监听数量。"""
    import psutil

    label = _paths(instance)["pid"].name.split(".")[1]
    recorded = []
    for path in cfg.TUNNEL_DIR.glob(f"v2.{label}.*-{int(instance.port)}.pid"):
        try:
            process = _managed_process(path)
            if process is None:
                continue
            args = process.cmdline()
            forward = args[args.index("-R") + 1].split(":")
            port = int(forward[1])
            if port >= 49152 and _paths(replace(instance, remote_proxy_port=port))["pid"] == path:
                recorded.append((process.create_time(), port))
        except (Failure, OSError, psutil.Error, ValueError, IndexError):
            continue
    return [port for _, port in sorted(recorded, reverse=True)[:2]]


def _try_alternate_tunnel(candidate, reporter):
    import psutil

    port = candidate.remote_port
    reporter.check_cancel()
    availability = remote_port_open(candidate, timeout=10)
    if availability.state is PortState.OPEN:
        # 上次可能已建好备用隧道，但尚未保存实例。只复用能确认归属的旧转发。
        try:
            owned = _owned_process(candidate)
            if owned is None:
                return False
        except (psutil.Error, OSError, Failure):
            return False
        consecutive_timeouts = True
        for attempt in range(2):
            health = test_remote_proxy(candidate, timeout=15)
            reporter.check_cancel()
            try:
                same_owner = owned == _owned_process(candidate)
            except (psutil.Error, OSError, Failure):
                same_owner = False
            if not same_owner:
                raise Failure(f"备用端口 {port} 的进程身份在探测期间发生变化或无法核实，未复用、回收或新建隧道。")
            if health.state in (ProxyState.HEALTHY, ProxyState.UPSTREAM_HTTP_ERROR):
                # 完整的目标 HTTP 响应已经验证传输。限流等上游错误不能触发换端口。
                if health.state is ProxyState.UPSTREAM_HTTP_ERROR:
                    reporter.warn(proxy_failure_message(health) + f" 复用已核实身份的备用隧道 {port}。")
                return True
            consecutive_timeouts = consecutive_timeouts and health.state is ProxyState.PROXY_TIMEOUT
            if health.state is ProxyState.PROXY_CONNECT_REJECTED:
                break
            if attempt == 0:
                reporter.warn(proxy_failure_message(health))
                reporter.step(f"复查备用代理 {port}，暂不分配新端口")
                time.sleep(2)
                reporter.check_cancel()
        if consecutive_timeouts or health.state is ProxyState.PROXY_ENDPOINT_UNREACHABLE:
            availability = remote_port_open(candidate, timeout=10)
            reporter.check_cancel()
            if availability.state is PortState.OPEN and consecutive_timeouts:
                reporter.warn(f"备用端口 {port} 仍在监听，但连续两次未收到 CONNECT 响应；保留旧进程并检查其他端口。")
                return False
            if availability.state is not PortState.CLOSED:
                raise Failure(f"备用端口 {port} 未确认 CLOSED，保留现有隧道，未分配新端口。详情：{availability.detail}")
        else:
            raise Failure(proxy_failure_message(health) +
                          f" 备用隧道 {port} 的传输状态未通过验证，已保留现有进程，未分配新端口。")
    if availability.state is not PortState.CLOSED:
        raise Failure(f"无法确认远端备用端口 {port} 的状态，保留原配置。详情：{availability.detail}")
    # 远端已经明确拒绝连接。只回收这个候选端口、有创建时间的本实例旧进程。
    pid_file = _paths(candidate)["pid"]
    if pid_file.exists():
        try:
            process = _managed_process(pid_file, candidate)
            if process is not None:
                saved = _pid_identity(pid_file)
                if not saved or saved[2] is None or not _same_path(saved[1], candidate.identity_path):
                    return False
                reporter.check_cancel()
                if process != _managed_process(pid_file, candidate):
                    return False
            _stop_instance_record(pid_file, process, reporter)
        except (psutil.Error, OSError, Failure) as error:
            reporter.warn(f"跳过无法安全回收的备用端口 {port}：{error}")
            return False
        if pid_file.exists():
            return False
    if next(_instance_records(candidate), None) is not None:
        return False
    try:
        _launch_and_verify_tunnel(candidate, reporter)
    except ForwardBindFailure:
        # 探测后其他监听者可能先绑定。只在本次进程已回滚且端口确实开放时换候选。
        if pid_file.exists() or remote_port_open(candidate).state is not PortState.OPEN:
            raise
        reporter.warn(f"备用端口 {port} 在绑定前已被占用，继续检查下一端口。")
        return False
    return True


def _start_alternate_tunnel(instance, reporter):
    reporter.warn(f"保留远端 {instance.remote_port} 的现有监听，检查本实例的备用端口。")
    # 同一 SSH 端点上的不同账号也共享 TCP 端口。其他记录当前使用的端口留给原实例。
    tried = {other.remote_port for other in load_instances() if other.same_address(instance.host, instance.port)
             and (other.name, other.user) != (instance.name, instance.user)}
    tried.add(instance.remote_port)
    dynamic = secrets.SystemRandom().sample(range(49152, 65536), DYNAMIC_PORT_ATTEMPTS)
    for port in chain((int(instance.proxy_port),), _recorded_alternate_ports(instance), ALTERNATE_REMOTE_PORTS, dynamic):
        if port in tried:
            continue
        tried.add(port)
        candidate = replace(instance, remote_proxy_port=port)
        if _try_alternate_tunnel(candidate, reporter):
            instance.remote_proxy_port = None if port == int(instance.proxy_port) else port
            reporter.ok(f"已切换到远端代理 127.0.0.1:{port}，继续使用本机 Clash 端口 {instance.proxy_port}。")
            return "managed"
    raise Failure("首选及本轮动态候选端口均不可用，已保留原隧道和端口。再次连接会选择新的动态候选。")


def start_reverse_tunnel(instance, reporter):
    """建立或复用代理，并标明本地是否有对应的受管隧道。"""
    port = instance.remote_port
    reporter.step(f"检查 AutoDL 端口 {port} 是否已经能通过代理访问 ChatGPT")
    probe = test_remote_proxy(instance)
    if probe.state is ProxyState.PROXY_TIMEOUT:
        reporter.warn(proxy_failure_message(probe))
        reporter.step(f"稍后复查远端代理 {port}，确认是否只是短暂中断")
        time.sleep(2)
        reporter.check_cancel()
        probe = test_remote_proxy(instance, timeout=15)
        reporter.check_cancel()
        if probe.state is ProxyState.PROXY_TIMEOUT:
            availability = remote_port_open(instance)
            if availability.state is PortState.OPEN:
                reporter.warn(f"远端 {port} 仍在监听，代理连续两次超时。")
                return _start_alternate_tunnel(instance, reporter)
            if availability.state is not PortState.CLOSED:
                raise Failure(f"无法确认远端 {port} 的监听状态，保留原隧道。详情：{availability.detail}")
            # 旧监听刚刚消失。重走常规探测，再决定是否在原端口启动。
            probe = test_remote_proxy(instance, timeout=15)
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
    reporter.check_cancel()
    stop_tunnel(instance, reporter)
    if next(_instance_records(instance), None) is not None:
        raise Failure("之前的 SSH 隧道进程未能安全停止，已取消重复启动。请检查本地隧道日志或重启工具后重试。")
    try:
        return _launch_and_verify_tunnel(instance, reporter)
    except ForwardBindFailure:
        if _paths(instance)["pid"].exists() or remote_port_open(instance).state is not PortState.OPEN:
            raise
        return _start_alternate_tunnel(instance, reporter)


def _launch_and_verify_tunnel(instance, reporter):
    import psutil

    port = instance.remote_port
    paths = _paths(instance)
    reporter.step(f"启动 SSH 反向隧道（远端 127.0.0.1:{port} -> 本地 Clash {instance.proxy_port}）")
    cfg.LOG_DIR.mkdir(parents=True, exist_ok=True)
    cfg.TUNNEL_DIR.mkdir(parents=True, exist_ok=True)
    args = [require_tools()["ssh"], *ssh_args(instance), "-N", "-o", "ExitOnForwardFailure=yes",
            "-E", str(paths["log"]), "-R", f"127.0.0.1:{port}:127.0.0.1:{int(instance.proxy_port)}", instance.target]
    try:
        log_start = paths["log"].stat().st_size if paths["log"].is_file() else 0
        process = _launch(args, paths)
    except OSError as error:
        raise Failure(f"无法启动 SSH 隧道进程：{error}") from None

    ready = False
    temp_pid = paths["pid"].with_suffix(".pid.tmp")
    try:
        # 先记录 PID，确保工具崩溃或用户取消时仍可识别并清理该进程。
        try:
            created = psutil.Process(process.pid).create_time()
        except psutil.NoSuchProcess:
            raise _tunnel_failure(port, _details(paths, log_start)) from None
        except (OSError, psutil.Error) as error:
            raise Failure(f"无法登记 SSH 进程的创建时间：{error}") from None
        record = f"{process.pid}\n{created}"
        if instance.identity_path != cfg.KEY_PATH:
            record += "\n" + instance.key_name
        temp_pid.write_text(record, encoding="utf-8")
        os.replace(temp_pid, paths["pid"])

        time.sleep(2)
        if process.poll() is not None:
            raise _tunnel_failure(port, _details(paths, log_start))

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
                reporter.check_cancel()
                if process.poll() is not None:
                    raise _tunnel_failure(port, _details(paths, log_start))
                ready = True
                reporter.ok("SSH 反向隧道已建立，AutoDL 可以访问 ChatGPT。")
                return "managed"
            if process.poll() is not None:
                raise _tunnel_failure(port, _details(paths, log_start))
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
            elif paths["pid"].is_file():
                reporter.warn(f"未能确认 SSH 隧道进程已退出，保留 PID 文件以便安全重试：{paths['pid']}")
            else:
                reporter.warn(f"未能登记或确认 SSH 进程 {process.pid} 已退出，请核对本地隧道日志：{paths['log']}")


def _pid_signature(pid_file):
    """两代文件名都以 SSH 端口结尾。旧 safe_name 不包含点号。"""
    stem = pid_file.stem
    prefix, _, port = stem.rpartition("-")
    if (not re.fullmatch(r"[A-Za-z0-9_-]+|v2\.[0-9a-f]{32}\.[0-9a-f]{32}", prefix)
            or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        return None
    return stem, int(port)


def _same_path(value, expected):
    return os.path.normcase(os.path.abspath(value)) == os.path.normcase(os.path.abspath(str(expected)))


def _managed_process(pid_file, instance=None):
    """按启动时的独立参数核对身份，包括旧版 PID 和日志位置。"""
    import psutil

    try:
        saved = _pid_identity(pid_file)
        if not saved:
            return None
        signature = _pid_signature(pid_file)
        if signature is None:
            return None
        safe, ssh_port = signature
        pid, saved_identity, created = saved
        process = psutil.Process(pid)
        if created is not None and process.create_time() != created:
            return None
        arguments = process.cmdline()
        if process.name().casefold() not in ("ssh.exe", "ssh"):
            return None
        if not arguments or not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+", arguments[-1]):
            return None
        user, host = arguments[-1].split("@")
        switches = set()
        fields = {"-i": [], "-E": [], "-p": [], "-R": [], "-o": [], "-F": []}
        args = iter(arguments[1:-1])
        for flag in args:
            if flag in ("-N", "-T"):
                switches.add(flag)
            elif flag in fields:
                value = next(args, None)
                if not value:
                    return None
                fields[flag].append(value)
            else:
                return None
        if switches != {"-N", "-T"} or any(len(fields[f]) != 1 for f in ("-i", "-E", "-p", "-R")):
            return None
        if fields["-F"] not in ([], ["none"]):  # 旧版隧道没有 -F。
            return None
        options = {value.casefold() for value in fields["-o"]}
        required = {"identitiesonly=yes", "batchmode=yes", "exitonforwardfailure=yes"}
        allowed = required | {"serveraliveinterval=30", "serveralivecountmax=3", "stricthostkeychecking=accept-new",
                              "identityfile=none", "connecttimeout=15"}
        if not required <= options <= allowed:
            return None
        identity, log = fields["-i"][0], fields["-E"][0]
        if not os.path.isabs(identity) or not _same_path(identity, saved_identity):
            return None
        expected_logs = (cfg.LOG_DIR / f"tunnel-{safe}.log", cfg.APP_ROOT / "logs" / f"tunnel-{safe}.log")
        if not os.path.isabs(log) or not any(_same_path(log, expected) for expected in expected_logs):
            return None
        if fields["-p"] != [str(ssh_port)]:
            return None
        forward = re.fullmatch(r"127\.0\.0\.1:([1-9]\d{0,4}):127\.0\.0\.1:([1-9]\d{0,4})", fields["-R"][0])
        if not forward:
            return None
        remote_port, proxy_port = map(int, forward.groups())
        if max(remote_port, proxy_port) > 65535:
            return None
        if instance and (user != instance.user or not instance.same_address(host, ssh_port)
                         or proxy_port != int(instance.proxy_port) or remote_port != instance.remote_port):
            return None
        if safe.startswith("v2."):
            endpoint = _endpoint_tag(user, host, ssh_port, proxy_port, remote_port)
            if not safe.endswith(f".{endpoint}-{ssh_port}"):
                raise Failure("隧道 PID 记录与进程的连接信息不符。")
        elif remote_port != proxy_port:
            return None
        return process
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None


def _orphan_process(pid_file):
    return _managed_process(pid_file)


def _orphan_pid_files(instances):
    known = set()
    legacy = {}
    for item in instances:
        known.add(_paths(item)["pid"])
        legacy.setdefault(_legacy_pid(item), []).append(item)
    for pid_file in sorted(cfg.TUNNEL_DIR.glob("*.pid")):
        if pid_file in known:
            continue
        try:
            if any(_managed_process(pid_file, item) is not None for item in legacy.get(pid_file, ())):
                continue
        except Exception:
            # 无法读取旧进程详情时，它仍可能属于已保存的实例。
            continue
        yield pid_file


def list_orphans(instances):
    """列出 PID 文件仍在、但已经没有实例记录可以管理的隧道。"""
    if not cfg.TUNNEL_DIR.exists():
        return []
    orphans = []
    for pid_file in _orphan_pid_files(instances):
        try:
            process = _orphan_process(pid_file)
        except Exception:
            orphans.append({"name": pid_file.name, "pid": None, "running": False, "status_unknown": True})
            continue
        orphans.append({"name": pid_file.name,
                        "pid": process.pid if process is not None else None,
                        "running": process is not None})
    return orphans


def stop_orphans(instances, reporter, *, records_only=False):
    """清理过期 PID 记录。仅在允许停止时终止身份已验证的遗留隧道。"""
    import psutil

    stopped = 0
    found = False
    for pid_file in _orphan_pid_files(instances):
        found = True
        try:
            process = _orphan_process(pid_file)
        except Exception as error:
            reporter.warn(f"无法验证 {pid_file.name} 的进程身份，已跳过：{error}")
            continue
        if process is None:
            pid_file.unlink(missing_ok=True)
            reporter.ok(f"已清理过期或身份不匹配的 PID 记录：{pid_file.name}")
            continue
        if records_only:
            reporter.warn(f"遗留隧道 PID {process.pid} 仍在运行，已保留进程和记录。")
            continue
        try:
            _terminate_verified_process(process)
            pid_file.unlink(missing_ok=True)
            stopped += 1
            reporter.ok(f"已停止孤儿隧道进程 {process.pid}（{pid_file.name}）。")
        except psutil.NoSuchProcess:
            pid_file.unlink(missing_ok=True)
            reporter.ok(f"遗留隧道进程已退出，已清理 PID 记录：{pid_file.name}")
        except Exception as error:
            reporter.warn(f"未能停止 {pid_file.name}：{error}")
    if not found:
        reporter.info("没有需要清理的过期隧道记录。" if records_only else "没有需要停止的孤儿隧道进程。")
    return stopped

