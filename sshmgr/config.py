"""常量、路径、错误类型与消息输出。

路径与 AutoDL Manager v1.1.2（PowerShell 版）完全一致，两个版本共用同一份
实例记录、隧道 PID 文件、日志目录和本地 SSH 密钥。
其他模块通过 ``config.X`` 在调用时读取这些路径，测试可以直接替换模块属性。
"""
import os
import threading
from datetime import datetime
from pathlib import Path

PROXY_PORT = 7897
WORK_DIR = "/root/autodl-tmp/graduation-design"
ALIAS = "autodl-current"

_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
_HOME = Path(os.environ.get("USERPROFILE") or Path.home())

APP_ROOT = _LOCAL / "AutoDLManager"
CONFIG_DIR = APP_ROOT / "config"
# Logs live beside this toolkit by default. With the requested installation path,
# this resolves to E:\\AutoDL-SSH-Tools\\AutoDL-Toolkit\\logs.
# Set AUTODL_TOOLKIT_LOG_DIR to override it without changing source code.
TOOLKIT_ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = Path(os.environ.get("AUTODL_TOOLKIT_LOG_DIR") or TOOLKIT_ROOT / "logs")
TUNNEL_DIR = APP_ROOT / "tunnels"
INSTANCES_FILE = CONFIG_DIR / "instances.json"

SSH_DIR = _HOME / ".ssh"
SSH_CONFIG = SSH_DIR / "config"
KNOWN_HOSTS = SSH_DIR / "known_hosts"
KEY_PATH = SSH_DIR / "codex_autodl_region42"
PUB_KEY_PATH = SSH_DIR / "codex_autodl_region42.pub"


class Failure(Exception):
    """可直接展示给用户的失败原因。"""


class Cancelled(Exception):
    """用户在网页上取消了任务。"""


class SessionLog:
    """每次启动服务创建一份会话日志，与 PowerShell 版的 session-*.log 放在同一目录。"""

    LABELS = {"ok": "OK: ", "warn": "WARN: ", "fail": "FAIL: ", "remote": "REMOTE: "}

    def __init__(self):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        self.name = f"session-web-{stamp}.log"
        self._lock = threading.Lock()
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # 日志目录不可用时不阻止 SSH 管理服务启动

    @property
    def path(self):
        return LOG_DIR / self.name

    def write(self, level, text):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {self.LABELS.get(level, '')}{text}"
        try:
            with self._lock:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except OSError:
            pass  # 日志写入失败不应中断 SSH 操作

    def read(self):
        if not self.path.exists():
            return ""
        return self.path.read_text(encoding="utf-8", errors="replace")


SESSION_LOG = SessionLog()


class Reporter:
    """收集给用户看的消息，并同步写入会话日志。

    后台任务（jobs.Job）继承它，增加网页交互（确认、输入密码）与取消。
    同步的快捷操作（删除记录、停止隧道）直接使用本类收集结果消息。
    """

    cancel_requested = False

    def __init__(self):
        self.messages = []

    def emit(self, level, text, sensitive=False):
        self.messages.append({"level": level, "text": text})
        if not sensitive:
            SESSION_LOG.write(level, text)

    def step(self, text):
        self.check_cancel()  # 每个步骤开始前响应取消，避免取消后还去启动隧道等后续操作
        self.emit("step", text)

    def ok(self, text):
        self.emit("ok", text)

    def warn(self, text):
        self.emit("warn", text)

    def fail(self, text):
        self.emit("fail", text)

    def info(self, text):
        self.emit("info", text)

    def detail(self, text):
        self.emit("detail", text)

    def remote(self, text):
        self.emit("remote", text)

    def progress(self, done, total, phase="download"):
        """下载进度；后台任务会覆盖为可轮询的状态，其它场景忽略。"""
        pass

    def secret(self, text):
        """一次性验证码等敏感输出：只显示在网页上，不写入日志。"""
        self.emit("secret", text, sensitive=True)

    def log_only(self, text):
        SESSION_LOG.write("info", text)

    def check_cancel(self):
        if self.cancel_requested:
            raise Cancelled()

    def confirm(self, text):
        raise Failure("该操作需要在网页上确认，当前调用方式不支持交互。")

    def password(self, text):
        raise Failure("该操作需要在网页上输入密码，当前调用方式不支持交互。")
