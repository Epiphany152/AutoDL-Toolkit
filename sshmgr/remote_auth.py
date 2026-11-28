"""在实例上通过 SSH 标准输入运行，仅依赖 Python 标准库。"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class AuthError(Exception):
    """可直接展示的诊断，禁止包含响应正文、配置或密钥。"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def model_directory(url, key, version):
    request = Request(url + "/models?client_version=" + version,
                      headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        handlers = [NoRedirect()]
        if url.startswith("http://"):  # 仅允许回环 HTTP；密钥不经过系统代理。
            handlers.append(ProxyHandler({}))
        with build_opener(*handlers).open(request, timeout=15) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise AuthError("模型目录过大，未更改认证。")
        if key.encode("ascii") in raw:
            raise AuthError("模型目录包含敏感内容，已停止配置。")
        data = json.loads(raw)
    except HTTPError as error:
        if error.code in (404, 405, 501):
            return {"kind": "unavailable"}
        raise AuthError("读取服务商模型目录失败（HTTP %d），请核对端点、Key 和访问权限。" % error.code)
    except (OSError, ValueError):
        raise AuthError("无法读取模型目录，请检查实例网络、Base URL 和响应格式。")
    if isinstance(data, dict) and isinstance(data.get("models"), list) and data["models"]:
        if all(isinstance(m, dict) and isinstance(m.get("slug"), str) and m["slug"] for m in data["models"]):
            return {"kind": "native", "count": len(data["models"])}
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        ids = [m["id"] for m in data["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)
               and m["id"].strip()]
        if any(key in model for model in ids):
            raise AuthError("模型目录包含敏感内容，已停止配置。")
        if ids:
            return {"kind": "ids", "ids": list(dict.fromkeys(ids))}
    raise AuthError("服务商返回了空的或无法识别的模型目录，请核对 Base URL 及密钥权限。")


def catalog(ids):
    # Codex 官方网关最小目录格式。仅有 ID 时不宣称模型支持推理级别等可选能力。
    try:
        raw = subprocess.check_output(["codex", "debug", "models", "--bundled"], timeout=10,
                                      stderr=subprocess.DEVNULL)
        bundled = {m["slug"]: m for m in json.loads(raw)["models"]}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        bundled = {}
    models = []
    for index, name in enumerate(ids):
        model = bundled.get(name) or {"slug": name, "display_name": name,
                        "base_instructions": "Help the user with their coding tasks.", "supported_in_api": True,
                        "shell_type": "shell_command", "supported_reasoning_levels": [], "support_verbosity": False,
                        "truncation_policy": {"mode": "tokens", "limit": 10000}, "experimental_supported_tools": []}
        models.append(dict(model, priority=index, visibility="list", supported_in_api=True))
    return {"models": models}


def config_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def inspect(home, data):
    codex = shutil.which("codex")
    if not codex:
        raise AuthError("远端登录 Shell 未找到 Codex CLI，请先完成实例初始化。")
    raw = config_bytes(home / "config.toml")
    result = subprocess.run([codex, "-c", 'model_provider="openai"', "login", "status"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    status = result.stdout.decode("utf-8", "replace").lower()
    login = "none"
    if result.returncode == 0:
        login = "chatgpt" if "chatgpt" in status else "openai_key" if "api key" in status else "unknown"
    elif "not logged in" not in status:
        login = "unknown"
    state = {"home": str(home), "config": raw.decode("utf-8"), "digest": hashlib.sha256(raw).hexdigest(),
             "login": login, "keys": [p.name for p in home.glob("autodl-key-*") if p.is_file() and p.stat().st_size]}
    if data.get("base_url"):
        version = subprocess.check_output([codex, "--version"], timeout=10, stderr=subprocess.DEVNULL)
        match = re.search(rb"\d+\.\d+\.\d+", version)
        state["directory"] = model_directory(data["base_url"], data["key"], match[0].decode() if match else "")
    return state


def private_write(path, content):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def apply(home, data):
    import fcntl  # AutoDL 实例运行 Linux
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = home.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise AuthError("远端 Codex 目录需要归当前用户所有，且不能允许组或其他用户写入。")
    config = (home / "config.toml").resolve()
    # 同一远端用户可能由多个 Toolkit 管理。先核对读取时的版本，再原子切换。
    lock = os.open(str(home), os.O_RDONLY)
    created = []
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if hashlib.sha256(config_bytes(config)).hexdigest() != data["digest"]:
            raise AuthError("远端配置刚刚发生变化，请重新查看认证状态后重试。")
        generation = data["generation"]
        if not re.fullmatch("[0-9a-f]{32}", generation):
            raise AuthError("认证配置版本无效。")
        if "key" in data:
            path = home / ("autodl-key-" + generation)
            private_write(path, data["key"])
            created.append(path)
        if data.get("ids"):
            path = home / ("autodl-models-" + generation + ".json")
            private_write(path, json.dumps(catalog(data["ids"])))
            created.append(path)
        private_write(config, data["config"])
        created.clear()
        for name in data["retire"]:
            if re.fullmatch(r"autodl-(key-[0-9a-f]{32}|models-[0-9a-f]{32}\.json)", name):
                (home / name).unlink(missing_ok=True)
    finally:
        for path in created:
            path.unlink(missing_ok=True)
        os.close(lock)
    return {}


if __name__ == "__main__":
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        payload = json.load(sys.stdin)
        result = inspect(home, payload) if payload["action"] == "inspect" else apply(home, payload)
        print(json.dumps(result))
    except AuthError as error:
        print(json.dumps({"error": str(error)}))
    except Exception:
        print(json.dumps({"error": "远端认证操作失败，请检查 Codex 配置、文件权限和 CLI 版本。"}))
