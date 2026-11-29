"""在当前用户的 .ssh 目录管理 SSH 身份。配置仅保存文件名。"""
import json
import os
import re
import uuid
from pathlib import PureWindowsPath
from threading import Lock

from . import config as cfg
from .config import Failure
from .proc import require_tools, run
from .recycle import recycle_files

_lock = Lock()
_headers = {b"-----BEGIN " + kind + b" PRIVATE KEY-----" for kind in (b"OPENSSH", b"RSA", b"EC")}
_headers.update({b"-----BEGIN PRIVATE KEY-----", b"-----BEGIN ENCRYPTED PRIVATE KEY-----"})


class UnusableKey(Failure):
    """文件缺失、格式不支持或需要口令，不能用于自动登录。"""


def key_path(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w@()+-][\w .@()+-]{0,199}", name)
            or name.endswith((".", " ")) or PureWindowsPath(name).is_reserved()):
        raise Failure("请选择 .ssh 目录中列出的密钥。")
    return cfg.KEY_PATH.parent / name


def _private_key(path):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as handle:
            return handle.readline(64).rstrip() in _headers
    except OSError:
        return False


def default_key():
    try:
        name = json.loads((cfg.CONFIG_DIR / "ssh-identity.json").read_text(encoding="utf-8"))["name"]
    except FileNotFoundError:
        return cfg.KEY_PATH if cfg.KEY_PATH.exists() else key_path("autodl_toolkit")
    except (ValueError, TypeError, KeyError):
        raise Failure("本地 SSH 密钥设置无法读取，请重新选择密钥。") from None
    return key_path(name)


def choices():
    directory = cfg.KEY_PATH.parent
    names = []
    for path in directory.iterdir() if directory.is_dir() else ():
        try:
            key_path(path.name)
        except Failure:
            continue
        if _private_key(path):
            names.append(path.name)
    return {"directory": str(directory), "selected": default_key().name, "keys": sorted(names, key=str.casefold)}


def public_line(path):
    if not _private_key(path):
        raise UnusableKey("选定的 SSH 私钥已移动或不可用，请检查本机 .ssh 目录。")
    # 从私钥推导公钥，不信任可能不匹配的 .pub，也不弹出口令提示。
    code, out, _ = run([require_tools()["ssh-keygen"], "-y", "-P", "", "-f", str(path)])
    parts = out.strip().split()
    if code or len(parts) < 2 or not re.fullmatch(r"ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521)", parts[0]):
        raise UnusableKey("一键连接需要可免口令使用的 Ed25519、RSA 或 ECDSA 私钥。")
    return " ".join(parts[:2])


def _generate(path):
    if path.name.casefold() in {"config", "authorized_keys", "authorized_keys2", "known_hosts", "known_hosts.old",
                                "environment", "rc"} or path.name.casefold().endswith(".pub"):
        raise Failure("此文件名用于 SSH 配置或公钥，请换一个密钥名称。")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(os.path.lexists(p) for p in (path, str(path) + ".pub")):
        raise Failure("同名密钥文件已存在，请选择已有密钥或生成另一对。")
    code, _, _ = run([require_tools()["ssh-keygen"], "-t", "ed25519", "-C", "autodl-toolkit",
                      "-f", str(path), "-N", ""])
    if code or not _private_key(path):
        raise Failure("生成 SSH 密钥失败，请检查 OpenSSH Client 和 .ssh 目录写入权限。")


def _save_default(name):
    cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    settings = cfg.CONFIG_DIR / "ssh-identity.json"
    temp = settings.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps({"name": name}), encoding="utf-8")
        os.replace(temp, settings)
    finally:
        temp.unlink(missing_ok=True)


def generate(name=None):
    with _lock:
        path = key_path("autodl_toolkit" if name is None else name)
        if name is None and any(os.path.lexists(p) for p in (path, str(path) + ".pub")):
            path = key_path("autodl_toolkit_" + uuid.uuid4().hex[:12])
        _generate(path)
        _save_default(path.name)
        return choices()


def configure(name):
    with _lock:
        path = key_path(name)
        public_line(path)
        _save_default(path.name)
        return choices()


def delete_local(name, instances):
    with _lock:
        path = key_path(name)
        if not _private_key(path):
            raise Failure("未找到可删除的本地私钥，请刷新列表。")
        bound = [item.name for item in instances if item.identity_path == path]
        if bound:
            raise Failure("此密钥仍绑定到已保存实例：" + "、".join(bound))
        public = path.with_name(path.name + ".pub")
        paired = False
        if os.path.lexists(public):
            if public.is_symlink() or not public.is_file():
                raise Failure("同名 .pub 不是普通文件，已取消删除。")
            # 只移动配对的公钥。独立文件或其他项目的公钥留在原处。
            try:
                with public.open("rb") as handle:
                    paired = handle.readline(32768).split()[:2] == public_line(path).encode().split()
            except UnusableKey:
                pass
        selected = default_key() == path
        try:
            # 先处理公钥，中途失败时私钥仍可使用，重试会继续处理剩余文件。
            recycle_files([public, path] if paired else [path])
        except (OSError, Failure) as error:
            if paired and not public.exists() and path.exists():
                raise Failure("公钥已移入 Windows 回收站，私钥仍在原处。请重试，或从回收站还原公钥。") from error
            raise Failure(f"未能完成回收，请检查 Windows 回收站。{error}") from error
        finally:
            if selected and not os.path.lexists(path):
                (cfg.CONFIG_DIR / "ssh-identity.json").unlink(missing_ok=True)
        return choices()


def ensure_key_pair(reporter, instance, *, first_use=False):
    reporter.step("检查本地 SSH 身份文件")
    with _lock:
        path = instance.identity_path
        # 仅初次使用默认专用密钥时自动生成。用户选过的密钥丢失时不能悄悄替换。
        implicit = not (cfg.CONFIG_DIR / "ssh-identity.json").exists()
        if first_use and not path.exists() and implicit and path == key_path("autodl_toolkit"):
            _generate(path)
        public = public_line(path)
        if first_use and implicit:
            _save_default(path.name)
        return public
