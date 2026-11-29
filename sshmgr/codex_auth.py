"""读取并切换远端 Codex 提供方。密钥只通过 SSH stdin 发送。"""
import base64
import json
from pathlib import Path, PurePosixPath
import re
import shlex
from typing import Literal
from urllib.parse import urlsplit
import uuid

import tomlkit
from pydantic import BaseModel, ConfigDict, SecretStr

from .config import Failure
from .proc import run, ssh_command

PROVIDER = "autodl-toolkit"
LABELS = {"chatgpt": "ChatGPT 账号已登录", "openai_key": "OpenAI API Key 已登录",
          "none": "尚未登录", "unknown": "无法确认登录状态", "external": "由远端自定义服务商管理",
          "api_key": "已配置服务商 API Key", "missing_key": "服务商密钥文件缺失"}


class AuthChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["auto", "chatgpt", "api_key"] = "auto"
    base_url: str = ""
    api_key: SecretStr | None = None

    def checked(self):
        if self.mode != "api_key":
            if self.base_url or self.api_key is not None:
                raise Failure("请选择 API Key 方式后再填写服务商信息。")
            return self
        self.base_url = checked_url(self.base_url)
        key = self.api_key.get_secret_value() if self.api_key else ""
        if not re.fullmatch(r"[!-~]{1,4096}", key):
            raise Failure("请填写有效的 API Key，去掉空格和换行。")
        if key in self.base_url:
            raise Failure("Base URL 中不能包含 API Key，请将密钥仅填入密码框。")
        return self


def checked_url(value):
    url = value.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        valid = (parts.hostname and (parts.scheme == "https" or (parts.scheme == "http" and
                 parts.hostname in ("localhost", "127.0.0.1", "::1"))) and parts.port != 0
                 and parts.username is None and not any(c in url for c in "?#\\")
                 and not any(ord(c) <= 32 or ord(c) == 127 for c in url) and len(url) <= 2048)
    except ValueError:
        valid = False
    if not valid:
        raise Failure("请输入完整的 HTTPS Base URL，不含账号、查询参数或片段。本机回环端点也支持 HTTP。")
    return url


def remote(instance, action, **values):
    instance.validate()
    script = base64.b64encode(Path(__file__).with_name("remote_auth.py").read_bytes()).decode("ascii")
    python = "import base64;exec(base64.b64decode('%s'))" % script
    command = 'export PATH="$HOME/.local/bin:$PATH"; exec python3 -c ' + shlex.quote(python)
    code, output, _ = run(ssh_command(instance, "bash -lc " + shlex.quote(command), accept_new=False), timeout=55,
                          input_bytes=json.dumps(dict(action=action, **values)).encode("ascii"))
    if code:
        raise Failure("无法在目标实例执行认证操作，请检查 SSH 连接、已登记的主机指纹和远端 Python 3。")
    try:
        reply = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Failure("远端未返回有效的认证状态。") from None
    if "error" in reply:
        raise Failure(reply["error"])
    return reply


def document(state):
    try:
        return tomlkit.parse(state["config"])
    except ValueError:
        raise Failure("远端 config.toml 格式错误，请修复后重试。") from None


def owned_key(provider, home):
    auth = provider.get("auth", {})
    args = auth.get("args", [])
    if auth.get("command") == "/bin/cat" and len(args) == 1:
        path = PurePosixPath(args[0])
        if path.parent == home and re.fullmatch("autodl-key-[0-9a-f]{32}", path.name):
            return path.name
    return None


def status(state):
    doc = document(state)
    selected = doc.get("model_provider", "openai")
    url = ""
    if selected == "openai":
        mode = state["login"]
    elif selected == PROVIDER:
        provider = doc.get("model_providers", {}).get(PROVIDER, {})
        key = owned_key(provider, PurePosixPath(state["home"]))
        mode = ("api_key" if key in state["keys"] else "missing_key") if key else "external"
        if key:
            url = checked_url(provider["base_url"])
    else:
        mode = "external"
    return {"mode": mode, "label": LABELS[mode], "base_url": url}


def login_chatgpt(instance, job):
    from .codex import device_code_login

    if not device_code_login(instance, job) or remote(instance, "inspect")["login"] != "chatgpt":
        raise Failure("未完成 ChatGPT 授权，未切换服务商。")


def configure(instance, job, choice, *, saved=False, reauthenticate=False):
    job.step("读取远端 Codex 认证配置")
    use_key = choice.mode == "api_key"
    credentials = {"base_url": choice.base_url, "key": choice.api_key.get_secret_value()} if use_key else {}
    state = remote(instance, "inspect", **credentials)
    active = status(state)
    job.info(active["label"])
    if reauthenticate and (choice.mode != "chatgpt" or active["mode"] != "chatgpt"):
        raise Failure("当前认证方式已变化，请重新打开 Codex 认证查看状态。")
    if choice.mode == "auto":
        if active["mode"] in ("missing_key", "unknown"):
            job.warn("请在实例卡片的「Codex 认证」中检查或更新设置。")
            return
        if active["mode"] != "none" or not job.confirm("尚未登录 Codex。是否现在启动 ChatGPT 设备代码登录？"):
            return
    doc = document(state)
    if not use_key and doc.get("openai_base_url") and doc["openai_base_url"].rstrip("/") != "https://api.openai.com/v1":
        raise Failure("远端已为内置 OpenAI 服务商指定其他地址，请先检查 openai_base_url 再启用 ChatGPT。")
    if choice.mode == "chatgpt" and active["mode"] == "chatgpt":
        if reauthenticate:
            login_chatgpt(instance, job)
            job.ok("此实例的 ChatGPT 账号已重新登录。")
        else:
            job.ok("此实例已在使用 ChatGPT 账号。")
        return
    home = PurePosixPath(state["home"])
    generation = uuid.uuid4().hex
    providers = doc.get("model_providers", {})
    previous = providers.get(PROVIDER)
    old_key = owned_key(previous, home) if previous is not None else None
    if previous is not None and not old_key:
        raise Failure("远端已存在同名的自定义服务商，无法安全更新 autodl-toolkit 配置。")
    retire = [old_key] if old_key else []
    current_catalog = PurePosixPath(doc.get("model_catalog_json", ""))
    if current_catalog.parent == home and re.fullmatch(r"autodl-models-[0-9a-f]{32}\.json", current_catalog.name):
        retire.append(current_catalog.name)
        del doc["model_catalog_json"]
    payload = {}
    if use_key:
        job.step("配置服务商认证和可选模型")
        provider = {"name": "Toolkit API", "base_url": choice.base_url, "wire_api": "responses",
                    "auth": {"command": "/bin/cat", "args": [str(home / ("autodl-key-" + generation))]}}
        directory = state["directory"]
        if directory["kind"] == "native":
            provider["model_catalog_url"] = choice.base_url + "/models"
            job.info(f"服务商返回了 {directory['count']} 个模型。")
        elif directory["kind"] == "ids" and "model_catalog_json" not in doc:
            payload["ids"] = directory["ids"]
            doc["model_catalog_json"] = str(home / ("autodl-models-" + generation + ".json"))
            job.info(f"已读取 {len(payload['ids'])} 个模型，可在远端 Codex 会话中选择。")
        elif directory["kind"] == "unavailable":
            job.warn("服务商未开放模型目录，无法验证 Key 或列出模型；将使用远端 Codex 已有模型选项。")
        if "model_catalog_json" in doc and "ids" not in payload:
            job.info("使用远端已有的自定义模型目录。")
        payload["key"] = credentials["key"]
        doc.setdefault("model_providers", {})[PROVIDER] = provider
        doc["model_provider"] = PROVIDER
    else:
        if saved or state["login"] != "chatgpt":
            login_chatgpt(instance, job)
        if doc.get("model_provider", "openai") == "openai" and not old_key:
            return
        doc["model_provider"] = "openai"
        if old_key:
            del providers[PROVIDER]
    job.check_cancel()
    remote(instance, "apply", config=tomlkit.dumps(doc), digest=state["digest"],
           generation=generation, retire=retire, **payload)
    job.ok("远端 Codex 认证已更新。请重新连接桌面端 SSH 项目以加载配置。")
