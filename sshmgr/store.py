"""实例记录（instances.json）与 Windows SSH config 别名，格式与 PowerShell 版兼容。"""
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from uuid import uuid4

from . import config as cfg
from .config import Failure
from .identity import key_path

_USER = re.compile(r"[A-Za-z0-9._-]+")
_HOST = re.compile(r"[A-Za-z0-9.-]+")
_instances_lock = Lock()


class AmbiguousInstance(Failure):
    """旧记录或同一地址的多个账户需要更精确的选择。"""


class GroupConflict(Failure):
    """分组名称已占用，或操作目标已变更。"""


class InvalidGroupName(Failure):
    """分组名称不能用于显示。"""


class GroupFileError(Failure):
    """分组数据暂时不可读，实例记录仍可单独使用。"""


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
    group_key: str | None = None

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
                   group_key=record.get("GroupKey") if isinstance(record.get("GroupKey"), str) else None,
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
        if self.group_key is not None:
            record["GroupKey"] = self.group_key
        return record


def instance_id(instance):
    # 旧记录没有 ID。名称区分同地址记录，用户名或地址变更会让旧卡片失效。
    identity = [instance.name, instance.user, instance.host, int(instance.port)]
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def in_display_order(items):
    # 新记录追加在文件末尾，展示在手动排过序的实例之前。
    return sorted(reversed(items), key=lambda item: (item.display_order is not None, item.display_order or 0))


def move_instance(moved_id, anchor_id, placement, *, within_group=False):
    with _instances_lock:
        records = _read_records()
        entries = _record_items(records)
        items = [item for _, item in entries]
        ordered = in_display_order(items)
        order = [instance_id(item) for item in ordered]
        if moved_id == anchor_id or order.count(moved_id) != 1 or order.count(anchor_id) != 1:
            return None
        if within_group:
            memberships = _read_groups().members
            source = ordered[order.index(moved_id)]
            anchor = ordered[order.index(anchor_id)]
            if memberships.get(source.group_key) != memberships.get(anchor.group_key):
                return None
        order.remove(moved_id)
        index = order.index(anchor_id) + (1 if placement == "after" else 0)
        order.insert(index, moved_id)
        ranks = {record_id: rank for rank, record_id in enumerate(order)}
        for record, item in entries:
            record["DisplayOrder"] = ranks[instance_id(item)]
        _write_json(cfg.INSTANCES_FILE, records)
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
    name = (name or "").strip()
    if not name:
        name = f"AutoDL-{user}@{host.lower()}:{port}"
        if len(name) > 100:  # 卡片操作的名称字段最多 100 个字符。
            digest = hashlib.sha256(name.encode()).hexdigest()[:12]
            name = f"{name[:87]}-{digest}"
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    return Instance(name=name, user=user, host=host, port=port, updated_at=stamp).validate()


def safe_name(instance):
    """与 PowerShell 版 Get-InstanceSafeName 相同，用于隧道 PID 和日志文件名。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", instance.name)
    if not safe.strip():
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", instance.host)
    return f"{safe}-{instance.port}"


def _read_records():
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
        if not isinstance(data, list):
            raise ValueError("实例列表无效")
        return data
    except (TypeError, ValueError) as error:
        raise Failure(f"实例配置文件格式错误：{path}（{error}）") from None


def _record_items(records):
    try:
        return [(record, Instance.from_record(record)) for record in records if isinstance(record, dict)]
    except (TypeError, ValueError) as error:
        raise Failure(f"实例配置文件格式错误：{cfg.INSTANCES_FILE}（{error}）") from None


def load_instances():
    return [item for _, item in _record_items(_read_records())]


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(json.dumps(data, indent=4, ensure_ascii=True), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _write_instances(items):
    _write_json(cfg.INSTANCES_FILE, [item.to_record() for item in items])


@dataclass
class InstanceGroups:
    names: dict[str, str]
    members: dict[str, str]

    def write(self):
        # 删除后又新建的同名实例有全新的 GroupKey；顺带回收已消失记录的分组标记。
        live = {r["GroupKey"] for r in _read_records() if isinstance(r, dict) and isinstance(r.get("GroupKey"), str)}
        members = {key: group for key, group in self.members.items() if key in live}
        _write_json(cfg.CONFIG_DIR / "instance-groups.json", {"Groups": self.names, "Members": members})


def _read_groups():
    path = cfg.CONFIG_DIR / "instance-groups.json"
    if not path.exists():
        return InstanceGroups({}, {})
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        names, members = data["Groups"], data["Members"]
        if not isinstance(names, dict) or not isinstance(members, dict):
            raise ValueError("分组目录无效")
        if not all(isinstance(name, str) for name in names.values()) or any(group not in names for group in members.values()):
            raise ValueError("分组名称或归属无效")
        return InstanceGroups(names, members)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise GroupFileError(f"无法读取实例分组文件：{path}（{error}）") from None


def load_grouped_instances():
    with _instances_lock:
        return load_instances(), _read_groups()


def save_group(name, *, group_id=None):
    name = name.strip()
    if not name or len(name) > 60 or not name.isprintable() or name == "未分组":
        raise InvalidGroupName("分组名称须为 1–60 个可显示字符，且不能使用「未分组」。")
    with _instances_lock:
        catalog = _read_groups()
        if group_id is not None and group_id not in catalog.names:
            raise GroupConflict("该分组已删除，请刷新后重试。")
        if any(key != group_id and value.casefold() == name.casefold() for key, value in catalog.names.items()):
            raise GroupConflict("分组名称已存在，请使用其他名称。")
        group_id = group_id or uuid4().hex
        catalog.names[group_id] = name
        catalog.write()
    return {"id": group_id, "name": name}


def delete_group(group_id):
    with _instances_lock:
        catalog = _read_groups()
        if group_id not in catalog.names:
            raise GroupConflict("该分组已删除，请刷新后重试。")
        del catalog.names[group_id]
        catalog.members = {key: group for key, group in catalog.members.items() if group != group_id}
        catalog.write()


def set_instance_group(record_id, group_id):
    with _instances_lock:
        catalog = _read_groups()
        if group_id is not None and group_id not in catalog.names:
            raise GroupConflict("目标分组已删除，请刷新后重试。")
        records = _read_records()
        entries = _record_items(records)
        matches = [record for record, item in entries if instance_id(item) == record_id]
        if len(matches) != 1:
            raise GroupConflict("实例记录已变更或不唯一，请刷新后重试。")
        record = matches[0]
        key = record.get("GroupKey")
        if key is not None and not isinstance(key, str):
            raise GroupConflict("该实例的分组标识无效，无法移动。")
        if key and sum(item.group_key == key for _, item in entries) != 1:
            raise GroupConflict("多条记录共用同一个分组标识，无法单独移动。")
        if catalog.members.get(key) == group_id:
            return
        if not key:
            # 先持久化身份，最后一次原子替换才发布归属。中断后仍在原组，重试沿用同一身份。
            key = record["GroupKey"] = uuid4().hex
            _write_json(cfg.INSTANCES_FILE, records)
        if group_id is None:
            del catalog.members[key]
        else:
            catalog.members[key] = group_id
        catalog.write()


def previous_record(items, instance):
    same_account = [item for item in items if item.user == instance.user and item.same_address(instance.host, instance.port)]
    named = [item for item in same_account if item.name.casefold() == instance.name.casefold()]
    matches = named or same_account
    if len(matches) > 1:
        raise AmbiguousInstance("该 SSH 账户和地址已有多条记录，请填写要更新的实例名称。")
    return next(iter(matches), None)


def shares_authorization(instance, public):
    return any(other.user == instance.user and other.same_address(instance.host, instance.port)
               and instance_id(other) != instance_id(instance)
               and (other.public_key == public or other.identity_path == instance.identity_path)
               for other in load_instances())


def save_instance(instance, reporter, *, replace_id=None):
    """同一账户和地址可更新名称。跨地址迁移须指定已确认的原记录。"""
    with _instances_lock:
        records = _read_records()
        entries = _record_items(records)
        items = [item for _, item in entries]
        if replace_id is None:
            previous = previous_record(items, instance)
        else:
            sources = [item for item in items if instance_id(item) == replace_id]
            if len(sources) != 1:
                raise Failure("原实例记录已变更或删除，请刷新后重试。")
            previous = sources[0]
            moving = previous.user != instance.user or not previous.same_address(instance.host, instance.port)
            if moving and previous_record(items, instance) is not None:
                raise Failure("迁移的目标已有实例记录，请刷新后重试。")
        if previous is not None:
            instance.display_order = previous.display_order
            instance.group_key = previous.group_key
            record = entries[items.index(previous)][0]
            for key in previous.to_record():
                record.pop(key, None)
            record.update(instance.to_record())
        else:
            instance.group_key = None
            records.append(instance.to_record())
        _write_json(cfg.INSTANCES_FILE, records)
    reporter.log_only(f"Saved instance: {instance.name} {instance.target}:{instance.port}")


def update_saved_remote_port(instance):
    """先记下已验证的新转发；初始化的其他步骤仍可能失败。"""
    with _instances_lock:
        records = _read_records()
        for record, saved in _record_items(records):
            if (saved.name.casefold() == instance.name.casefold() and saved.user == instance.user
                    and saved.same_address(instance.host, instance.port) and saved.proxy_port == instance.proxy_port):
                if instance.remote_proxy_port is None:
                    record.pop("RemoteProxyPort", None)
                else:
                    record["RemoteProxyPort"] = instance.remote_port
                _write_json(cfg.INSTANCES_FILE, records)
                return


def _locate(items, host, port, name=None, record_id=None):
    matches = [index for index, item in enumerate(items) if item.same_address(host, port)
               and (not name or item.name.casefold() == name.casefold())
               and (record_id is None or instance_id(item) == record_id)]
    if len(matches) > 1:
        raise AmbiguousInstance("该地址对应多个实例，请刷新列表并选择实例。")
    return next(iter(matches), None)


def find_instance(host, port, name=None, *, record_id=None):
    items = load_instances()
    index = _locate(items, host, port, name, record_id)
    return None if index is None else items[index]


def remove_instance(host, port, name=None, *, record_id=None):
    with _instances_lock:
        records = _read_records()
        entries = _record_items(records)
        items = [item for _, item in entries]
        index = _locate(items, host, port, name, record_id)
        if index is None:
            return None
        records.remove(entries[index][0])
        _write_json(cfg.INSTANCES_FILE, records)
        return items[index]
