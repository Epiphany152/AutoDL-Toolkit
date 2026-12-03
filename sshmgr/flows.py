"""完整操作流程，步骤顺序与 PowerShell 版菜单 1/2/3 一致。"""
from dataclasses import replace

from . import config as cfg
from .codex import initialize_remote
from .codex_auth import AuthChoice, configure
from .config import Cancelled
from .identity import UnusableKey, default_key, ensure_key_pair
from .keys import install_public_key, revoke_public_key, test_key_auth
from .proc import require_tools
from .sshconfig import update_alias
from .store import (instance_id, load_instances, new_instance, previous_record, save_instance, shares_authorization,
                    update_saved_remote_port)
from .tunnel import start_reverse_tunnel, test_local_clash


def connection_info(instance):
    return {"name": instance.name, "target": instance.target, "port": int(instance.port),
            "identity_file": str(instance.identity_path), "work_dir": instance.work_dir, "alias": cfg.ALIAS}


def complete_setup(instance, job, auth=None, *, replace_id=None):
    """对应 Complete-InstanceSetup -FullInitialization。"""
    test_local_clash(job, instance.proxy_port)
    previous_port = instance.remote_port
    proxy_source = start_reverse_tunnel(instance, job)
    if instance.remote_port != previous_port:
        update_saved_remote_port(instance)

    job.step("执行远程环境检查与幂等初始化")
    initialize_remote(instance, job)
    job.ok("远程环境检查完成。")

    configure(instance, job, auth or AuthChoice())

    # 先落盘记录，再切换别名：即使别名写入失败，实例仍然可以在列表中重试连接，
    # 而不是让 autodl-current 指向一条不存在的记录。
    save_instance(instance, job, replace_id=replace_id)
    update_alias(instance, job)
    job.result = {**connection_info(instance), "proxy_source": proxy_source}
    job.ok("实例配置已保存。SSH 隧道在后台运行；关闭本工具不会主动关闭隧道。")
    job.warn("Clash Verge 需要保持运行。若本地电脑关机、睡眠或网络断开，隧道会中断。")


def authenticate(instance, previous, job, *, confirm_password=False):
    same_account = previous and previous.user == instance.user and previous.same_address(instance.host, instance.port)
    old_public = previous.public_key if same_account else ""
    try:
        public = ensure_key_pair(job, instance, first_use=previous is None)
    except UnusableKey:
        if not previous:
            raise
        public = ""
    if same_account and not old_public:
        old_public = public
    verified = bool(public) and test_key_auth(instance, job)
    if previous and not verified:
        selected = default_key()
        if selected != instance.identity_path:
            job.warn(f"原密钥 {instance.identity_path.name} 不可用，尝试当前默认密钥 {selected.name}。")
            instance.key_name = selected.name
            public = ensure_key_pair(job, instance)
            verified = test_key_auth(instance, job)
        elif not public:
            raise UnusableKey("实例密钥和当前默认密钥均不可用，请在本地环境中选择可用密钥。")
    if not verified:
        if confirm_password and not job.confirm("密钥认证未通过。是否尝试使用 AutoDL 密码重新部署公钥？"):
            raise Cancelled()
        install_public_key(instance, public, job)
    instance.public_key = public
    if same_account and old_public and old_public != public:
        if shares_authorization(previous, old_public):
            job.warn("同一远端账户的另一条实例记录仍使用旧密钥，已保留其授权。")
        else:
            revoke_public_key(instance, old_public)
            job.ok("已验证新密钥，并撤销该账户上旧公钥的授权。")
    if same_account and (previous.identity_path != instance.identity_path or previous.public_key != public):
        # 后续的代理或 Codex 初始化可能失败。已验证的密钥应与远端实际授权保持一致。
        save_instance(replace(previous, key_name=instance.key_name, public_key=public), job,
                      replace_id=instance_id(previous))
        if previous.identity_path != instance.identity_path and not old_public:
            job.warn("旧记录没有公钥，原私钥也无法读取；请手动核对服务器上的历史授权。")


def initialize(job, mode, user, host, port, name, auth=None):
    """菜单 2（克隆实例 / 更新连接）与菜单 3（新实例初始化）。"""
    require_tools()
    if mode == "clone":
        job.info("克隆实例 / 更新连接：如果克隆时保留了系统盘，通常已经有公钥、Codex 和登录状态；会逐项检查，缺少才补齐。")
    else:
        job.info("新实例初始化：首次连接可能需要输入一次 AutoDL SSH 密码，用于部署本地公钥。密码不会保存。")
    name = (name or "").strip()
    instance = new_instance(user, host, port, name)
    items = load_instances()
    previous = previous_record(items, instance)
    if previous is None and mode == "clone" and name:
        named = [item for item in items if item.user == user and item.name.casefold() == instance.name.casefold()]
        if len(named) == 1:
            source = named[0]
            if job.confirm(f"将「{source.name}」从 {source.target}:{source.port} 迁移到 {instance.target}:{port}？"
                           "选“是”将在初始化成功后更新原记录，选“否”将保留原记录并另存。"):
                previous = source
    if previous:
        if not name:
            instance.name = previous.name
        instance.key_name = previous.key_name
        instance.work_dir = previous.work_dir
        instance.proxy_port = previous.proxy_port
        instance.remote_proxy_port = previous.remote_proxy_port
    else:
        instance.key_name = default_key().name
    job.info(f"实例：{instance.name}（{instance.target}:{instance.port}）")
    authenticate(instance, previous, job)
    # 记录和别名都由 complete_setup 在全部步骤成功后写入；初始化中途失败时
    # 不会留下「看起来已完成」的实例或指向未完成实例的 autodl-current。
    complete_setup(instance, job, auth, replace_id=instance_id(previous) if previous else None)


def change_auth(job, instance, auth, reauthenticate=False):
    """独立修改这个远端用户的 Codex 认证，不重做初始化或切换 SSH 别名。"""
    configure(instance, job, auth, saved=True, reauthenticate=reauthenticate)


def connect_saved(job, instance):
    """菜单 1（连接已有实例）。"""
    require_tools()
    instance.validate()
    job.info(f"实例：{instance.name}（{instance.target}:{instance.port}）")
    previous = instance
    instance = replace(previous)
    authenticate(instance, previous, job, confirm_password=True)
    complete_setup(instance, job, replace_id=instance_id(previous))
