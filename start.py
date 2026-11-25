"""启动自包含的 AutoDL Toolkit，并在浏览器中打开工作台。

先探测是否已在运行，再独占端口启动服务。
"""
import asyncio
import json
import os
import socket
import time
import webbrowser
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import uvicorn

HOST = "127.0.0.1"
PORT = int(os.environ.get("AUTODL_TOOLKIT_PORT") or 8765)
URL = f"http://{HOST}:{PORT}"
OPEN_BROWSER = os.environ.get("AUTODL_TOOLKIT_NO_BROWSER", "").strip() not in ("1", "true", "yes")


def probe(path, timeout=1.5):
    # 绕过系统代理访问本机服务。冷启动时本机服务可能短暂无响应，
    # 0.5 秒会把「正在启动」误判成「端口被其他程序占用」。
    try:
        with build_opener(ProxyHandler({})).open(URL + path, timeout=timeout) as response:
            return json.load(response)
    except (OSError, URLError, ValueError):
        return None


def running_service(retries=2):
    for attempt in range(max(1, int(retries))):
        meta = probe("/api/ssh/meta")
        if isinstance(meta, dict) and meta.get("service") == "autodl-toolkit":
            return "toolkit"
        task = probe("/api/task")
        if isinstance(task, dict) and "phase" in task and isinstance(task.get("attempts"), int):
            return "grab"
        if attempt + 1 < retries:
            time.sleep(0.2)
    return None


def handle_existing(kind):
    if kind == "toolkit":
        print("AutoDL Toolkit 已在运行，正在打开工作台。")
        if OPEN_BROWSER:
            webbrowser.open(URL)
        return
    raise RuntimeError(f"原版 AutoDL Grab 正在使用端口 {PORT}。请先关闭它的启动窗口，再启动 AutoDL Toolkit。")


async def serve(server, listener):
    # SystemExit 不能从后台任务逃出，否则会中断事件循环。
    try:
        await server.serve(sockets=[listener])
    except SystemExit as error:
        raise RuntimeError("服务启动失败，请查看上方错误。") from error


async def main():
    existing = await asyncio.to_thread(running_service)
    if existing:
        handle_existing(existing)
        return
    import hub

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((HOST, PORT))
        except OSError:
            # 可能另一个窗口正在启动。
            for _ in range(10):
                existing = await asyncio.to_thread(running_service, 1)
                if existing:
                    handle_existing(existing)
                    return
                await asyncio.sleep(0.2)
            raise RuntimeError(f"端口 {PORT} 已被占用或无法使用，请检查已有的启动窗口。") from None
        server = uvicorn.Server(uvicorn.Config(hub.app, host=HOST, port=PORT, workers=1))
        running = asyncio.create_task(serve(server, listener))
        while not server.started and not running.done():
            await asyncio.sleep(0.1)
        if server.started:
            print(f"AutoDL Toolkit 已启动：{URL}  （SSH 连接页面：{URL}/ssh）")
            print("保持本窗口运行；关闭窗口会停止抢卡服务，但不会关闭已建立的 SSH 隧道。")
            if OPEN_BROWSER:
                webbrowser.open(URL)
        await running


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as error:
        print(error)
        raise SystemExit(1) from None
