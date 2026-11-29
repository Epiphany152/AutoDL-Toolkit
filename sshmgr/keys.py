"""本地密钥、密钥认证探测，以及通过网页输入密码部署公钥。"""
import re
import shlex
from pathlib import Path

from . import config as cfg
from .config import Failure
from .proc import require_tools, run, run_ssh, tail

KEY_OK = "AUTODL_KEY_AUTH_OK"


def _accepts_identity(instance):
    try:
        connect(instance).close()
    except paramiko_module().AuthenticationException as error:
        # Paramiko 也用 AuthenticationException 表示认证期间超时或传输中断。
        if isinstance(error, paramiko_module().BadAuthenticationType) or str(error) == "Authentication failed.":
            return False
        raise Failure("SSH 认证未能完成，请检查网络和服务器状态。") from None
    return True


def test_key_auth(instance, reporter, retries=1):
    """False 只表示服务器明确拒绝认证；网络与指纹异常直接报告。

    retries 限制「清理旧指纹后重新验证」的次数，避免主机指纹持续变化时无限递归。
    """
    reporter.step("检查 SSH 密钥认证")
    code, out, err = run_ssh(instance, f"printf '{KEY_OK}\\n'", timeout=60)
    text = out + err
    if code == 0 and KEY_OK in out.splitlines():
        # ssh.exe 也可能使用用户 config 中额外配置的 IdentityFile 或复用已有连接。
        # 用只加载该实例私钥的连接核实，避免把另一把密钥误记为已授权。
        if not _accepts_identity(instance):
            return False
        reporter.ok("SSH 私钥认证成功，无需输入服务器密码。")
        return True
    if re.search(r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed", text, re.I):
        reporter.warn("本地保存的 SSH 主机指纹与当前服务器不一致。")
        if retries <= 0:
            raise Failure("清理旧主机指纹后仍检测到主机指纹变化，已停止，避免连接到可能被冒充的主机。")
        if not reporter.confirm("只有在确认这是你刚创建或克隆的新 AutoDL 实例时，才删除该地址端口的旧指纹。是否继续？"):
            raise Failure("用户取消了 SSH 主机指纹变更确认。为避免连接到未经确认的主机，已停止操作。")
        known = instance.host if int(instance.port) == 22 else f"[{instance.host}]:{instance.port}"
        code, _, _ = run([require_tools()["ssh-keygen"], "-R", known])
        if code != 0:
            raise Failure("清理旧 SSH 主机指纹失败。")
        reporter.ok("已删除该主机地址对应的旧指纹，重新验证新实例。")
        return test_key_auth(instance, reporter, retries - 1)
    if code == 255 and re.search(rf"^{re.escape(instance.target)}: Permission denied \([^\n]+\)\.?\s*$",
                                 err, re.MULTILINE | re.IGNORECASE):
        reporter.warn("服务器未接受此实例的 SSH 密钥。")
        return False
    raise Failure(f"无法验证 {instance.target}:{instance.port}，请检查网络和实例状态。{tail(err or out)}")


def paramiko_module():
    try:
        import paramiko
    except ImportError:
        raise Failure("缺少 paramiko 组件。请重新运行 Start-AutoDL-Toolkit.bat 安装依赖。") from None
    return paramiko


def connect(instance, password=None):
    """用 paramiko 连接：给了 password 用密码认证，否则用实例绑定的私钥。

    主机指纹只认 known_hosts 中已有的记录（前面的 ssh.exe 探测会按 accept-new 记录新主机），
    不认识或不一致的主机一律拒绝。认证失败时抛出 paramiko.AuthenticationException。
    """
    paramiko = paramiko_module()
    client = paramiko.SSHClient()
    if cfg.KNOWN_HOSTS.exists():
        client.load_system_host_keys(str(cfg.KNOWN_HOSTS))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    options = dict(hostname=instance.host.lower(), port=int(instance.port), username=instance.user,
                   timeout=15, banner_timeout=30, auth_timeout=30, allow_agent=False, look_for_keys=False)
    if password is None:
        try:
            options["pkey"] = paramiko.PKey.from_path(instance.identity_path)
        except (OSError, ValueError, TypeError, paramiko.SSHException, paramiko.UnknownKeyType):
            client.close()
            raise Failure("无法读取实例绑定的 SSH 私钥，请在本地环境中检查密钥。") from None
    else:
        options["password"] = password
    try:
        client.connect(**options)
    except paramiko.AuthenticationException:
        client.close()
        raise
    except paramiko.BadHostKeyException:
        client.close()
        raise Failure("服务器主机指纹与 known_hosts 记录不一致，已拒绝连接。") from None
    except paramiko.SSHException as error:
        client.close()
        if "known_hosts" in str(error):
            raise Failure("known_hosts 中还没有这台主机的指纹，已拒绝连接。请确认网络能连到实例后重试。") from None
        raise Failure(f"SSH 连接失败：{error}") from None
    except (paramiko.ssh_exception.NoValidConnectionsError, TimeoutError, ConnectionRefusedError):
        client.close()
        raise Failure(f"无法连接 {instance.host}:{instance.port}。请确认实例已开机且 SSH 端口可达。") from None
    except OSError as error:
        client.close()
        raise Failure(f"无法连接 {instance.host}:{instance.port}：{error}") from None
    return client


def edit_authorization(client, action, public):
    if action not in ("add", "remove") or not isinstance(public, str) or not re.fullmatch(
            r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+=*", public):
        raise Failure("实例的 SSH 公钥格式无效，请重新核对绑定的密钥。")
    operation = "部署" if action == "add" else "撤销"
    # Normalize line endings even when Git checks out the local script as CRLF.
    script = Path(__file__).with_name("remote_keys.sh").read_text(encoding="ascii").encode("ascii")
    command = shlex.join(["/bin/sh", "-s", "--", action, public]) + " 2>&1"
    try:
        stdin, stdout, _ = client.exec_command(command, timeout=30)
        with stdout.channel:
            with stdin:
                stdin.write(script)
            output = stdout.read()
            code = stdout.channel.recv_exit_status()
    except TimeoutError:
        raise Failure(f"{operation} SSH 公钥时等待服务器超时，请检查连接后重试。") from None
    except (OSError, EOFError, paramiko_module().SSHException):
        raise Failure(f"{operation} SSH 公钥时 SSH 通道中断，请重新连接后重试。") from None
    if code == 0 and b"AUTODL_AUTHORIZED_KEYS_OK" in output.splitlines():
        return

    # Remote shell output may contain account data. Only display known diagnostics.
    reason = f"远端脚本未确认完成（退出码 {code}）"
    for marker, detail in (
        (b"Read-only file system", "授权文件所在的文件系统为只读"),
        (b"No space left on device", "服务器空间不足"),
        (b"Disk quota exceeded", "服务器磁盘配额已用尽"),
        (b"Permission denied", "登录用户没有相应的文件权限"),
        (b"Operation not permitted", "服务器禁止修改该文件或其权限"),
        (b": not found", "服务器缺少处理授权文件的系统命令"),
        (b"AUTODL_KEYS_ERROR directory", "请检查 ~/.ssh 的所有者、权限及符号链接"),
        (b"AUTODL_KEYS_ERROR file", "授权文件必须是登录用户拥有的普通文件，且不能是符号链接或多重硬链接"),
        (b"AUTODL_KEYS_ERROR busy", "无法取得公钥写入锁，请确认其他更新已经结束后重试"),
        (b"AUTODL_KEYS_ERROR changed", "授权文件已被其他进程修改，请重试"),
        (b"AUTODL_KEYS_ERROR replace", "服务器无法替换现有授权文件"),
    ):
        if marker in output:
            reason = detail
            break
    raise Failure(f"{operation} SSH 公钥失败（~/.ssh/authorized_keys）：{reason}。")


def revoke_public_key(instance, public, *, verify_denied=False):
    try:
        with connect(instance) as client:
            edit_authorization(client, "remove", public)
    except paramiko_module().AuthenticationException:
        raise Failure("服务器拒绝了用于撤销授权的 SSH 密钥，请先连接并更新实例。") from None
    if verify_denied and _accepts_identity(instance):
        raise Failure("已检查 authorized_keys，但服务器仍接受这把密钥。请检查其他授权文件或 SSH 证书。")


def install_public_key(instance, pub_line, reporter):
    """通过网页输入的密码登录一次，并避免重复部署同一把公钥。"""
    reporter.step("将本地公钥部署到服务器")
    reporter.warn("需要输入 AutoDL 实例的 SSH 登录密码来部署本地公钥。密码只用于这一次连接，不会保存，也不会写入日志。")
    paramiko = paramiko_module()
    client = None
    for attempt in range(1, 4):
        suffix = f"（第 {attempt}/3 次）" if attempt > 1 else ""
        password = reporter.password(f"请输入 AutoDL 控制台提供的实例 SSH 登录密码{suffix}")
        if password is None:
            raise Failure("已取消输入密码，公钥未部署。")
        try:
            client = connect(instance, password=password)
            break
        except paramiko.AuthenticationException:
            reporter.warn("密码认证失败。")
        finally:
            password = None
    if client is None:
        raise Failure("密码认证连续失败 3 次，公钥未部署。请核对 AutoDL 控制台中的 SSH 密码。")
    try:
        edit_authorization(client, "add", pub_line)
    finally:
        client.close()
    if not test_key_auth(instance, reporter):
        raise Failure("公钥部署命令已执行，但随后密钥认证仍未通过。请检查服务器 ~/.ssh/authorized_keys 权限及公钥内容。")
    reporter.ok("公钥部署并验证成功。")
