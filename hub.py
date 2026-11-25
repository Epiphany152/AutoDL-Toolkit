"""AutoDL Toolkit：在 AutoDL Grab 的本地服务里加入「SSH 连接」页面。

不复制、不修改 AutoDLGrab-main 的代码：直接导入它的 FastAPI 应用，再挂上 SSH 管理路由和页面。
Grab 的登录浏览器配置和任务数据库仍在 AutoDLGrab-main/.local，与原版共用。
"""
import os
import sys
from pathlib import Path

from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

HERE = Path(__file__).resolve().parent
GRAB_ROOT = Path(os.environ.get("AUTODLGRAB_ROOT") or HERE.parent / "AutoDLGrab-main").resolve()
if not (GRAB_ROOT / "app.py").is_file():
    raise RuntimeError(f"找不到 AutoDL Grab：{GRAB_ROOT}。请让本目录与 AutoDLGrab-main 位于同一个上级目录，"
                       "或用环境变量 AUTODLGRAB_ROOT 指定其位置。")
if str(GRAB_ROOT) not in sys.path:
    sys.path.insert(0, str(GRAB_ROOT))

import app as grab  # noqa: E402  AutoDLGrab-main/app.py

from sshmgr.api import router as ssh_router  # noqa: E402

app = grab.app
WEB = HERE / "web"
PAGES = (("/", "GPU 抢卡", "grab"), ("/ssh", "SSH 连接", "ssh"))


def nav_html(active):
    links = []
    for href, label, key in PAGES:
        current = ' aria-current="page"' if key == active else ""
        links.append(f'<a href="{href}"{current}>{label}</a>')
    return '<nav class="hub-nav" aria-label="切换工具">' + "".join(links) + "</nav>"


def grab_page():
    """返回 Grab 原版首页，并在顶栏插入页面切换导航。找不到插入点时原样返回。"""
    html = (GRAB_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    marker = '<div class="toolbar">'
    if marker in html and "</head>" in html:
        html = html.replace("</head>", '<link rel="stylesheet" href="/hub/hub.css"></head>', 1)
        html = html.replace(marker, nav_html("grab") + marker, 1)
    return html


# 用带导航的版本替换 Grab 自带的首页路由，其余 Grab 路由保持不变。
app.router.routes[:] = [route for route in app.router.routes
                        if not (isinstance(route, Route) and route.path == "/")]


@app.get("/", include_in_schema=False)
def grab_panel():
    return HTMLResponse(grab_page(), headers={"Cache-Control": "no-cache"})


@app.get("/ssh", include_in_schema=False)
def ssh_panel():
    return FileResponse(WEB / "ssh.html", headers={"Cache-Control": "no-cache"})


@app.middleware("http")
async def hub_no_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/hub/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(ssh_router)
app.mount("/hub", StaticFiles(directory=WEB), name="hub")
