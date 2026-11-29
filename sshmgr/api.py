"""/api/ssh/* 路由。

所有修改类接口都用 POST：AutoDL Grab 的中间件只放行带 x-grab-panel 头、且来源为本机面板的 POST，
这样 SSH 管理接口自动获得同样的跨站请求防护。
"""
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config as cfg
from . import flows, terminal
from . import codex_auth
from .codex_auth import AuthChoice
from .config import SESSION_LOG, Failure, Reporter
from .jobs import JOBS
from .proc import tools
from .sshconfig import points_to, remove_alias_for
from .store import find_instance, in_display_order, instance_id, load_instances, move_instance, parse_ssh_command, remove_instance
from .tunnel import list_orphans, stop_orphans, stop_tunnel, tunnel_status

SERVICE = "autodl-toolkit"


class SshRoute(APIRoute):
    """Grab 的全局异常处理器会把未知异常一律显示成「市场请求失败」，这里先转换成真实原因。"""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI 的默认 422 可能回显整个嵌套对象或原始输入（含 API Key）。
                if request.url.path in ("/api/ssh/jobs/init", "/api/ssh/jobs/auth", "/api/ssh/instances/auth/status"):
                    raise HTTPException(422, "请求格式错误，请检查实例和认证设置。") from None
                raise
            except StarletteHTTPException:
                raise  # 由 FastAPI 正常返回 4xx
            except Failure as error:
                raise HTTPException(status_code=500, detail=str(error)) from None
            except OSError as error:
                raise HTTPException(status_code=500, detail=f"文件或进程操作失败：{error}") from None
            except Exception as error:
                raise HTTPException(status_code=500, detail=f"意外错误：{type(error).__name__}: {error}") from None

        return route


router = APIRouter(prefix="/api/ssh", route_class=SshRoute)


class Target(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    name: str | None = Field(default=None, max_length=100)  # 同地址有多条记录时用于精确定位


class InitRequest(BaseModel):
    mode: Literal["new", "clone"]
    command: str = Field(min_length=1, max_length=500)
    name: str = Field(default="", max_length=100)
    auth: AuthChoice = Field(default_factory=AuthChoice)


class DeleteRequest(Target):
    mode: Literal[1, 2, 3]


class InstanceId(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance_id: str = Field(pattern=r"^[0-9a-f]{64}$")


class AuthRequest(InstanceId):
    auth: AuthChoice


class MoveRequest(InstanceId):
    anchor_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    placement: Literal["before", "after"]


class TerminalRequest(InstanceId):
    shell: Literal["powershell", "cmd"] = "powershell"


class AnswerRequest(BaseModel):
    job_id: str
    prompt_id: str
    value: bool | str | None = None


class CancelRequest(BaseModel):
    job_id: str


def _fail(status, message):
    raise HTTPException(status_code=status, detail=message)


def _instance_or_404(target):
    instance = find_instance(target.host, target.port, target.name)
    if instance is None:
        _fail(404, "没有找到该实例记录，请刷新列表。")
    return instance


def _ensure_idle():
    if JOBS.busy:
        _fail(409, "有任务正在执行，请等待完成或先取消。")


@router.get("/meta")
def meta():
    found = tools()
    return {"service": SERVICE, "key_path": str(cfg.KEY_PATH), "proxy_port": cfg.PROXY_PORT,
            "app_root": str(cfg.APP_ROOT), "log_dir": str(cfg.LOG_DIR),
            "ssh_config": str(cfg.SSH_CONFIG), "alias": cfg.ALIAS,
            "session_log": str(SESSION_LOG.path), "tools_ready": all(found.values()),
            "missing_tools": [name for name, path in found.items() if not path]}


@router.get("/instances")
def instances():
    try:
        items = load_instances()
    except Failure as error:
        _fail(500, str(error))
    rows = []
    for item in in_display_order(items):
        try:
            alias = points_to(item)
        except OSError:
            alias = False
        rows.append({"terminal_id": instance_id(item),
                     "name": item.name, "user": item.user, "host": item.host, "port": int(item.port),
                     "proxy_port": int(item.proxy_port), "work_dir": item.work_dir,
                     "updated_at": item.updated_at,
                     "tunnel": tunnel_status(item), "alias": alias})
    try:
        # 初始化任务会先启动隧道、最后才保存实例；任务进行中不能把它当成孤儿。
        orphans = [] if JOBS.busy else list_orphans(items)
    except OSError:
        orphans = []
    return {"instances": rows, "busy": JOBS.busy, "orphans": orphans}


@router.post("/instances/move")
def move(request: MoveRequest):
    order = move_instance(request.instance_id, request.anchor_id, request.placement)
    if order is None:
        _fail(409, "实例记录已变更，请刷新后重新排序。")
    return {"order": order}


@router.post("/jobs/init")
def start_init(request: InitRequest):
    try:
        auth = request.auth.checked()
        user, host, port = parse_ssh_command(request.command)
    except Failure as error:
        _fail(400, str(error))
    title = "克隆实例 / 更新连接" if request.mode == "clone" else "新实例初始化"
    try:
        job = JOBS.start(request.mode, title, flows.initialize, request.mode, user, host, port, request.name, auth)
    except Failure as error:
        _fail(409, str(error))
    return {"job": job.snapshot()}


@router.post("/jobs/connect")
def start_connect(request: Target):
    instance = _instance_or_404(request)
    try:
        job = JOBS.start("connect", f"连接已有实例：{instance.name}", flows.connect_saved, instance)
    except Failure as error:
        _fail(409, str(error))
    return {"job": job.snapshot()}


def saved_instance(record_id):
    for instance in load_instances():
        if instance_id(instance) == record_id:
            return instance
    _fail(404, "实例记录已变更或删除，请刷新列表。")


@router.post("/instances/terminal")
def start_terminal(request: TerminalRequest):
    instance = saved_instance(request.instance_id)
    key_verified = terminal.open_terminal(instance, request.shell)
    return {"ok": True, "key_verified": key_verified}


@router.post("/instances/auth/status")
def auth_status(request: InstanceId):
    return codex_auth.status(codex_auth.remote(saved_instance(request.instance_id), "inspect"))


@router.post("/jobs/auth")
def change_auth(request: AuthRequest):
    instance = saved_instance(request.instance_id)
    try:
        auth = request.auth.checked()
        if auth.mode == "auto":
            raise Failure("请选择要使用的认证方式。")
    except Failure as error:
        _fail(400, str(error))
    try:
        job = JOBS.start("auth", f"更新 Codex 认证：{instance.name}", flows.change_auth, instance, auth)
    except Failure as error:
        _fail(409, str(error))
    return {"job": job.snapshot()}


@router.get("/job")
def current_job(job_id: str = "", since: int = 0):
    job = JOBS.current
    if job is None:
        return {"job": None}
    return {"job": job.snapshot(since if job_id == job.id else 0)}


@router.post("/job/answer")
def answer(request: AnswerRequest):
    job = JOBS.current
    if job is None or job.id != request.job_id or not job.answer(request.prompt_id, request.value):
        _fail(409, "该提示已失效，请刷新页面。")
    return {"ok": True}


@router.post("/job/cancel")
def cancel(request: CancelRequest):
    job = JOBS.current
    if job is None or job.id != request.job_id:
        _fail(409, "该任务已结束或不存在。")
    job.cancel()
    return {"ok": True}


@router.post("/instances/delete")
def delete(request: DeleteRequest):
    """菜单 4 的三种删除方式。不会删除共用密钥、服务器文件或 Codex 桌面端的连接记录。"""
    _ensure_idle()
    instance = _instance_or_404(request)
    reporter = Reporter()
    orphan_hint = ""
    if request.mode == 1:
        status = tunnel_status(instance)
        if status.get("running"):
            orphan_hint = (f" 该实例的隧道进程（PID {status.get('pid')}）仍在运行，"
                           "已转为列表下方的「未关联隧道」，可在那里停止。")
    stopped = None
    stop_warning = False
    if request.mode in (2, 3):
        message_count = len(reporter.messages)
        stopped = stop_tunnel(instance, reporter)
        stop_warning = any(item["level"] == "warn" for item in reporter.messages[message_count:])
        if stopped:
            reporter.warn("隧道停止后，后续新开的 Shell 会自动检测代理端口；已经打开的远程终端请执行 source ~/.bashrc 刷新当前代理环境。")
    alias_removed = False
    if request.mode == 3:
        alias_removed = remove_alias_for(instance, reporter)
    remove_instance(instance.host, instance.port, instance.name)
    if request.mode == 1:
        message = "已删除管理器记录；隧道和 SSH 配置保持不变。" + orphan_hint
    elif stopped:
        message = "已删除管理器记录并停止隧道。"
    elif stop_warning:
        message = "已删除管理器记录，但未能确认隧道已经停止；请检查上方提示。"
    else:
        message = "已删除管理器记录；未发现仍运行的管理器隧道。"
    if request.mode == 2:
        message += " SSH 配置保持不变。"
    elif request.mode == 3:
        message += (f" 已移除指向该实例的 {cfg.ALIAS} 别名。" if alias_removed
                    else f" {cfg.ALIAS} 未指向该实例或不存在，SSH 配置未修改。")
    reporter.ok(message)
    reporter.log_only(f"删除模式 {request.mode}；实例：{instance.name} [{instance.target}:{instance.port}]")
    return {"messages": reporter.messages}


@router.post("/orphans/stop")
def stop_orphaned_tunnels():
    """停止没有实例记录可管理的隧道（例如用模式 1 删除实例后留下的进程）。"""
    _ensure_idle()
    try:
        items = load_instances()
    except Failure as error:
        _fail(500, str(error))
    reporter = Reporter()
    stop_orphans(items, reporter)
    return {"messages": reporter.messages}


@router.post("/tunnel/stop")
def stop(request: Target):
    """菜单 5。"""
    _ensure_idle()
    instance = _instance_or_404(request)
    reporter = Reporter()
    stopped = stop_tunnel(instance, reporter)
    if stopped:
        reporter.warn("隧道停止后，后续新开的 Shell 会自动检测代理端口；已经打开的远程终端请执行 source ~/.bashrc 刷新当前代理环境。")
    elif not reporter.messages:
        reporter.warn("没有找到管理器为该实例启动、且仍在运行的隧道进程。")
    return {"messages": reporter.messages, "stopped": stopped}


@router.get("/log")
def session_log():
    """菜单 6：本次启动的操作日志（不含密码和一次性验证码）。"""
    return {"path": str(SESSION_LOG.path), "content": SESSION_LOG.read()}
