"""本地密钥、密钥认证探测，以及通过网页输入密码部署公钥。"""
import re

from . import config as cfg
from .config import Failure
from .proc import require_tools, run, run_ssh, tail

KEY_OK = "AUTODL_KEY_AUTH_OK"
DEPLOY_OK = "AUTODL_PUBLIC_KEY_INSTALLED"


def ensure_key_pair(reporter):
    """复用固定私钥；缺失时生成一次无口令 Ed25519 密钥（PowerShell 版也建议不设口令）。"""
    reporter.step("检查本地 SSH 身份文件")
    keygen = require_tools()["ssh-keygen"]
    cfg.KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not cfg.KEY_PATH.exists():
        reporter.warn("没有找到固定私钥，将生成一次新的 Ed25519 密钥（不设置密钥口令，以便一键连接）。")
        code, out, err = run([keygen, "-t", "ed25519", "-C", "codex-autodl", "-f", str(cfg.KEY_PATH), "-N", ""])
        if code != 0 or not cfg.KEY_PATH.exists():
            raise Failure("SSH 密钥生成失败。" + tail(out + err))
    if not cfg.PUB_KEY_PATH.exists():
        reporter.warn("公钥文件缺失，尝试从现有私钥重新导出公钥。")
        code, out, _ = run([keygen, "-y", "-f", str(cfg.KEY_PATH)])
        if code != 0 or not out.strip():
            raise Failure("无法从私钥导出公钥。请检查私钥是否设置了口令或文件是否损坏。")
        cfg.PUB_KEY_PATH.write_text(out.strip() + "\n", encoding="ascii")
    pub_line = cfg.PUB_KEY_PATH.read_text(encoding="ascii", errors="replace").strip()
    if not re.match(r"^ssh-ed25519\s+[A-Za-z0-9+/=]+", pub_line):
        raise Failure(f"公钥格式不正确：{cfg.PUB_KEY_PATH}")
    reporter.ok("本地私钥和公钥均可用。")
    return pub_line


def test_key_auth(instance, reporter, retries=1):
    """True 表示私钥认证成功；False 表示需要部署公钥（或连接暂时失败）。

    retries 限制「清理旧指纹后重新验证」的次数，避免主机指纹持续变化时无限递归。
    """
    reporter.step("检查 SSH 密钥认证")
    code, out, err = run_ssh(instance, f"printf '{KEY_OK}\\n'", timeout=60)
    text = out + err
    if code == 0 and KEY_OK in out:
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
    reporter.warn("当前实例尚未接受本地公钥，或 SSH 连接暂时失败。")
    if tail(text):
        reporter.detail(tail(text))
    reporter.log_only("SSH 密钥认证探测返回非零状态；将由调用流程决定是否尝试密码认证部署公钥。")
    return False


def paramiko_module():
    try:
        import paramiko
    except ImportError:
        raise Failure("缺少 paramiko 组件。请重新运行 Start-AutoDL-Toolkit.bat 安装依赖。") from None
    return paramiko


def connect(instance, password=None):
    """用 paramiko 连接：给了 password 用密码认证，否则用固定私钥。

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
        options["key_filename"] = str(cfg.KEY_PATH)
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
    except OSError as error:
        client.close()
        raise Failure(f"无法连接 {instance.host}:{instance.port}：{error}") from None
    return client


def install_public_key(instance, pub_line, reporter):
    """通过网页输入的密码登录一次，把公钥追加到 authorized_keys（不覆盖、不重复）。"""
    reporter.step("将本地公钥部署到服务器（只追加，不覆盖原有 authorized_keys）")
    escaped = pub_line.replace("'", "'\\''")
    command = ("umask 077; mkdir -p ~/.ssh; chmod 700 ~/.ssh; touch ~/.ssh/authorized_keys; "
               "chmod 600 ~/.ssh/authorized_keys; "
               f"if ! grep -qxF '{escaped}' ~/.ssh/authorized_keys; then "
               f"printf '%s\\n' '{escaped}' >> ~/.ssh/authorized_keys; fi; "
               f"chmod 600 ~/.ssh/authorized_keys; echo {DEPLOY_OK}")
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
        _, stdout, stderr = client.exec_command(command, timeout=60)
        output = stdout.read().decode("utf-8", "replace") + stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
    finally:
        client.close()
    if code != 0 or DEPLOY_OK not in output:
        raise Failure(f"公钥部署失败（exit code: {code}）。请检查 SSH 地址、端口和服务器状态。")
    if not test_key_auth(instance, reporter):
        raise Failure("公钥部署命令已执行，但随后密钥认证仍未通过。请检查服务器 ~/.ssh/authorized_keys 权限及公钥内容。")
    reporter.ok("公钥部署并验证成功。")
