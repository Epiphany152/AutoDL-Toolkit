"""实例记录（instances.json）与 Windows SSH config 别名，格式与 PowerShell 版兼容。"""
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from threading import Lock

from . import config as cfg
from .config import Failure
from .identity import key_path

_USER = re.compile(r"[A-Za-z0-9._-]+")
_HOST = re.compile(r"[A-Za-z0-9.-]+")
_instances_lock = Lock()


@dataclass
class Instance:
    name: str
    user: str
    host: str
    port: int
    proxy_port: int = cfg.PROXY_PORT
    work_dir: str = ""
    updated_at: str = ""
    display_order: int | None = None
    key_name: str = ""
    public_key: str = ""
    remote_proxy_port: int | None = None

    @property
    def remote_port(self):
        return int(self.proxy_port if self.remote_proxy_port is None else self.remote_proxy_port)

    @property
    def identity_path(self):
        return key_path(self.key_name) if self.key_name else cfg.KEY_PATH

    @property
    def target(self):
        return f"{self.user}@{self.host}"

    def same_address(self, host, port):
        return self.host.casefold() == str(host).casefold() and int(self.port) == int(port)

    def validate(self):
        # 用户名或主机名以 "-" 开头会被 ssh.exe 当成命令行选项，必须拒绝。
        if not _USER.fullmatch(self.user) or self.user.startswith("-"):
            raise Failure(f"SSH 用户名不合法：{self.user}")
        if not _HOST.fullmatch(self.host) or self.host[0] in "-.":
            raise Failure(f"SSH 主机名不合法：{self.host}")
        if not 1 <= int(self.port) <= 65535:
            raise Failure("SSH 端口不合法。")
        if not 1 <= int(self.proxy_port) <= 65535:
            raise Failure("代理端口不合法。")
        if not 1 <= self.remote_port <= 65535:
            raise Failure("远端代理端口不合法。")
        work_dir = str(self.work_dir or "").strip()
        if work_dir and (not work_dir.startswith("/") or "\n" in work_dir or "\r" in work_dir):
            raise Failure("远程工作目录必须是不含换行的绝对路径。")
        return self

    @classmethod
    def from_record(cls, record):
        remote_port = record.get("RemoteProxyPort")
        return cls(name=str(record.get("Name") or ""), user=str(record.get("User") or ""),
                   host=str(record.get("Host") or ""), port=int(record.get("Port") or 22),
                   proxy_port=int(record.get("ProxyPort") or cfg.PROXY_PORT),
                   remote_proxy_port=None if remote_port is None else int(remote_port),
                   work_dir=str(record.get("WorkDir") or ""),
                   key_name=str(record.get("IdentityFileName") or ""),
                   public_key=str(record.get("PublicKey") or ""),
                   updated_at=str(record.get("UpdatedAt") or ""),
                   display_order=record.get("DisplayOrder") if isinstance(record.get("DisplayOrder"), int) else None)

    def to_record(self):
        record = {"Name": self.name, "User": self.user, "Host": self.host, "Port": int(self.port),
                  "ProxyPort": int(self.proxy_port), "WorkDir": self.work_dir, "UpdatedAt": self.updated_at}
        if self.display_order is not None:
            record["DisplayOrder"] = self.display_order
        if self.key_name:
            record["IdentityFileName"] = self.key_name
        if self.public_key:
            record["PublicKey"] = self.public_key
        if self.remote_proxy_port is not None:
            record["RemoteProxyPort"] = self.remote_port
        return record


def instance_id(instance):
    # 旧记录没有 ID。名称区分同地址记录，用户名或地址变更会让旧卡片失效。
    identity = [instance.name, instance.user, instance.host, int(instance.port)]
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def in_display_order(items):
    # 新记录追加在文件末尾，展示在手动排过序的实例之前。
    return sorted(reversed(items), key=lambda item: (item.display_order is not None, item.display_order or 0))


def move_instance(moved_id, anchor_id, placement):
    with _instances_lock:
        items = load_instances()
        ordered = in_display_order(items)
        order = [instance_id(item) for item in ordered]
        if moved_id == anchor_id or order.count(moved_id) != 1 or order.count(anchor_id) != 1:
            return None
        order.remove(moved_id)
        index = order.index(anchor_id) + (1 if placement == "after" else 0)
        order.insert(index, moved_id)
        ranks = {record_id: rank for rank, record_id in enumerate(order)}
        for item in items:
            item.display_order = ranks[instance_id(item)]
        _write_instances(items)
        return order


def parse_ssh_command(text):
    """支持 `ssh -p PORT user@host` 与 `ssh user@host -p PORT`，返回 (user, host, port)。"""
    line = (text or "").strip()
    if not line:
        raise Failure("没有输入 SSH 命令。")
    port_match = re.search(r"(?:^|\s)-p\s+([0-9]+)", line)
    port = int(port_match.group(1)) if port_match else 22
    target = re.search(r"(?<!\S)(?P<target>[A-Za-z0-9._-]+@[A-Za-z0-9.-]+)(?!\S)", line)
    if not target:
        raise Failure("无法解析 SSH 命令。请粘贴类似：ssh -p 38960 root@region-42.seetacloud.com")
    user, host = target.group("target").split("@", 1)
    if not 1 <= port <= 65535:
        raise Failure("SSH 端口不合法。")
    return user, host, port


def new_instance(user, host, port, name=""):
    name = (name or "").strip() or f"AutoDL-{host}"
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    return Instance(name=name, user=user, host=host, port=port, updated_at=stamp).validate()


def safe_name(instance):
    """与 PowerShell 版 Get-InstanceSafeName 相同，用于隧道 PID 和日志文件名。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", instance.name)
    if not safe.strip():
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", instance.host)
    return f"{safe}-{instance.port}"


def load_instances():
    path = cfg.INSTANCES_FILE
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return [Instance.from_record(item) for item in data if isinstance(item, dict)]
    except (TypeError, ValueError) as error:
        raise Failure(f"实例配置文件格式错误：{path}（{error}）") from None


def _write_instances(items):
    cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # ensure_ascii：中文名称写成 \uXXXX 转义，Windows PowerShell 5.1 按任何编码读取都不会乱码。
    text = json.dumps([item.to_record() for item in items], indent=4, ensure_ascii=True)
    temp = cfg.INSTANCES_FILE.with_name(cfg.INSTANCES_FILE.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, cfg.INSTANCES_FILE)


def previous_record(items, instance):
    named = [item for item in items if item.name.casefold() == instance.name.casefold()]
    return next((item for item in named if item.same_address(instance.host, instance.port)), None) or (
        named[0] if named else next((item for item in items if item.same_address(instance.host, instance.port)), None))


def shares_authorization(instance, public):
    return any(other.user == instance.user and other.same_address(instance.host, instance.port)
               and instance_id(other) != instance_id(instance)
               and (other.public_key == public or other.identity_path == instance.identity_path)
               for other in load_instances())


def save_instance(instance, reporter):
    """按名称或 主机+端口 覆盖已有记录，否则追加（与 Save-Instance 相同）。"""
    with _instances_lock:
        items = load_instances()
        previous = previous_record(items, instance)
        if previous is not None:
            instance.display_order = previous.display_order
            items[items.index(previous)] = instance
        else:
            items.append(instance)
        _write_instances(items)
    reporter.log_only(f"Saved instance: {instance.name} {instance.target}:{instance.port}")


def update_saved_remote_port(instance):
    """先记下已验证的新转发；初始化的其他步骤仍可能失败。"""
    with _instances_lock:
        items = load_instances()
        for saved in items:
            if (saved.name.casefold() == instance.name.casefold() and saved.user == instance.user
                    and saved.same_address(instance.host, instance.port) and saved.proxy_port == instance.proxy_port):
                saved.remote_proxy_port = instance.remote_proxy_port
                _write_instances(items)
                return


def _locate(items, host, port, name=None):
    """优先按 名称+主机+端口 精确定位；文件里可能有两条同地址记录（与 PowerShell 版保存规则相同）。"""
    matches = [index for index, item in enumerate(items) if item.same_address(host, port)]
    exact = [index for index in matches if name is not None and items[index].name.casefold() == str(name).casefold()]
    return (exact or matches or [None])[0]


def find_instance(host, port, name=None):
    items = load_instances()
    index = _locate(items, host, port, name)
    return None if index is None else items[index]


def remove_instance(host, port, name=None):
    with _instances_lock:
        items = load_instances()
        index = _locate(items, host, port, name)
        if index is None:
            return None
        removed = items.pop(index)
        _write_instances(items)
        return removed
