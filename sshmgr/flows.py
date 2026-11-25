"""完整操作流程，步骤顺序与 PowerShell 版菜单 1/2/3 一致。"""
from . import config as cfg
from .codex import device_code_login, initialize_remote, test_codex_auth
from .config import Cancelled
from .keys import ensure_key_pair, install_public_key, test_key_auth
from .proc import require_tools
from .sshconfig import update_alias
from .store import new_instance, save_instance
from .tunnel import start_reverse_tunnel, test_local_clash


def connection_info(instance):
    return {"name": instance.name, "target": instance.target, "port": int(instance.port),
            "identity_file": str(cfg.KEY_PATH), "work_dir": instance.work_dir, "alias": cfg.ALIAS}


def complete_setup(instance, job):
    """对应 Complete-InstanceSetup -FullInitialization。"""
    test_local_clash(job, instance.proxy_port)
    start_reverse_tunnel(instance, job)

    job.step("执行远程环境检查与幂等初始化")
    initialize_remote(instance, job)
    job.ok("远程环境检查完成。")

    ready = test_codex_auth(instance, job)
    if not ready and job.confirm("尚未检测到 ChatGPT 登录。是否现在启动设备代码登录？"):
        device_code_login(instance, job)
        ready = test_codex_auth(instance, job)
    if not ready:
        job.warn("服务器初始化已完成，但 ChatGPT 认证仍待完成。可稍后在 AutoDL 终端运行：codex login --device-auth")

    # 先落盘记录，再切换别名：即使别名写入失败，实例仍然可以在列表中重试连接，
    # 而不是让 autodl-current 指向一条不存在的记录。
    save_instance(instance, job)
    update_alias(instance, job)
    job.result = connection_info(instance)
    job.ok("实例配置已保存。SSH 隧道在后台运行；关闭本工具不会主动关闭隧道。")
    job.warn("Clash Verge 需要保持运行。若本地电脑关机、睡眠或网络断开，隧道会中断。")


def initialize(job, mode, user, host, port, name):
    """菜单 2（克隆实例 / 更新连接）与菜单 3（新实例初始化）。"""
    require_tools()
    if mode == "clone":
        job.info("克隆实例 / 更新连接：如果克隆时保留了系统盘，通常已经有公钥、Codex 和登录状态；会逐项检查，缺少才补齐。")
    else:
        job.info("新实例初始化：首次连接可能需要输入一次 AutoDL SSH 密码，用于部署本地公钥。密码不会保存。")
    instance = new_instance(user, host, port, name)
    job.info(f"实例：{instance.name}（{instance.target}:{instance.port}）")
    pub_line = ensure_key_pair(job)
    if not test_key_auth(instance, job):
        install_public_key(instance, pub_line, job)
    # 记录和别名都由 complete_setup 在全部步骤成功后写入；初始化中途失败时
    # 不会留下「看起来已完成」的实例或指向未完成实例的 autodl-current。
    complete_setup(instance, job)


def connect_saved(job, instance):
    """菜单 1（连接已有实例）。"""
    require_tools()
    instance.validate()
    job.info(f"实例：{instance.name}（{instance.target}:{instance.port}）")
    pub_line = ensure_key_pair(job)
    if not test_key_auth(instance, job):
        if not job.confirm("密钥认证未通过。是否尝试使用 AutoDL 密码重新部署公钥？"):
            job.warn("已取消连接：未重新部署公钥。")
            raise Cancelled()
        install_public_key(instance, pub_line, job)
    complete_setup(instance, job)
