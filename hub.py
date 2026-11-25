"""AutoDL Toolkit：在同一个 FastAPI 应用中提供 GPU 抢卡和 SSH 管理。"""
import os
from pathlib import Path

from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

HERE = Path(__file__).resolve().parent
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
_data_override = os.environ.get("AUTODLGRAB_DATA", "").strip()
_data_path = Path(_data_override).expanduser() if _data_override else _LOCAL / "AutoDLToolkit" / "grab"
if not _data_path.is_absolute():
    _data_path = HERE / _data_path
os.environ["AUTODLGRAB_DATA"] = str(_data_path.resolve())

from grab import app as grab  # noqa: E402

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
    html = (grab.ROOT / "static" / "index.html").read_text(encoding="utf-8")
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
