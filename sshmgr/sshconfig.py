"""维护 Windows ~/.ssh/config 中管理器专属的 autodl-current 配置块。"""
import os
import re
import stat
import tempfile
from pathlib import Path

from . import config as cfg

START_MARKER = "# >>> AUTODL MANAGER CURRENT >>>"
END_MARKER = "# <<< AUTODL MANAGER CURRENT <<<"
_BLOCK = re.compile("^" + re.escape(START_MARKER) + r"\r?\n.*?^" + re.escape(END_MARKER) + r"\r?\n?",
                    re.MULTILINE | re.DOTALL)


def _read():
    path = cfg.SSH_CONFIG
    if not path.exists():
        return ""
    # newline=""：保留原有换行符；surrogateescape：即使有非 UTF-8 内容也能原样写回用户自己的配置。
    with open(path, encoding="utf-8-sig", errors="surrogateescape", newline="") as handle:
        return handle.read()


def _write(text):
    path = cfg.SSH_CONFIG.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".autodl-ssh-")
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            if os.name == "nt":
                # ReplaceFileW retains the original Windows access control list.
                import ctypes
                replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
                replace.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                    ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)
                if not replace(str(path), str(temp), None, 0, None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                return
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def update_alias(instance, reporter):
    """与 Update-LocalSshConfig 相同：删除旧管理块，在文件末尾写入指向当前实例的新块。"""
    reporter.step(f"更新 Windows SSH 配置别名 {cfg.ALIAS}")
    content = _BLOCK.sub("", _read())
    identity = str(instance.identity_path).replace("\\", "/")
    block = "\r\n".join([
        START_MARKER,
        f"Host {cfg.ALIAS}",
        f"    HostName {instance.host}",
        f"    User {instance.user}",
        f"    Port {instance.port}",
        f'    IdentityFile "{identity}"',
        "    IdentitiesOnly yes",
        "    ServerAliveInterval 30",
        "    ServerAliveCountMax 3",
        END_MARKER,
    ])
    text = content.rstrip()
    if text.strip():
        text += "\r\n\r\n"
    text += block + "\r\n"
    _write(text)
    reporter.ok(f"已写入 SSH 别名：ssh {cfg.ALIAS}")


def alias_target():
    """返回管理块当前指向的 (user, host, port)；没有管理块时返回 None。"""
    match = _BLOCK.search(_read())
    if not match:
        return None
    block = match.group(0)
    host = re.search(r"(?mi)^\s*HostName\s+(\S+)\s*$", block)
    user = re.search(r"(?mi)^\s*User\s+(\S+)\s*$", block)
    port = re.search(r"(?mi)^\s*Port\s+(\d+)\s*$", block)
    if not (host and user and port):
        return None
    return user.group(1), host.group(1), int(port.group(1))


def points_to(instance):
    target = alias_target()
    return bool(target and target[0].casefold() == instance.user.casefold()
                and target[1].casefold() == instance.host.casefold() and target[2] == int(instance.port))


def remove_alias_for(instance, reporter):
    """与 Remove-ManagedSshAliasForInstance 相同：只有管理块确实指向该实例时才删除。

    返回是否真的删除了管理块，供删除流程给出准确的提示。
    """
    reporter.step(f"检查是否需要移除本地 SSH 别名 {cfg.ALIAS}")
    if not cfg.SSH_CONFIG.exists():
        reporter.warn("Windows SSH config 不存在，无需清理。")
        return False
    content = _read()
    if not _BLOCK.search(content):
        reporter.warn(f"没有找到管理器维护的 {cfg.ALIAS} 配置块，未修改 SSH config。")
        return False
    if not points_to(instance):
        reporter.warn(f"{cfg.ALIAS} 当前指向其他实例，保留该 SSH 配置。")
        return False
    _write(_BLOCK.sub("", content, count=1).rstrip() + "\r\n")
    reporter.ok(f"已移除指向该实例的 {cfg.ALIAS} 配置块。")
    return True
