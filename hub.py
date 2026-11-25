"""AutoDL Toolkit：在同一个 FastAPI 应用中提供 GPU 抢卡和 SSH 管理。"""
import os
from pathlib import Path

from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

HERE = Path(__file__).resolve().parent
FRONTEND = HERE / "frontend"
SHARED = FRONTEND / "shared"
COMPAT = FRONTEND / "compat"
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
_data_override = os.environ.get("AUTODLGRAB_DATA", "").strip()
_data_path = Path(_data_override).expanduser() if _data_override else _LOCAL / "AutoDLToolkit" / "grab"
if not _data_path.is_absolute():
    _data_path = HERE / _data_path
os.environ["AUTODLGRAB_DATA"] = str(_data_path.resolve())

from grab import app as grab  # noqa: E402

from sshmgr.api import router as ssh_router  # noqa: E402

app = grab.app
PAGE_MARKER = "<!-- SHARED_NAV -->"
INDICATOR = '<span class="hub-nav-indicator" aria-hidden="true"></span>'
PAGES = {"grab": FRONTEND / "grab" / "index.html", "ssh": FRONTEND / "ssh" / "index.html"}


def render_navigation(active):
    template = (SHARED / "navigation.html").read_text(encoding="utf-8")
    replacements = {
        "{{GRAB_CURRENT}}": ' aria-current="page"' if active == "grab" else "",
        "{{SSH_CURRENT}}": ' aria-current="page"' if active == "ssh" else "",
        "{{GRAB_INDICATOR}}": INDICATOR if active == "grab" else "",
        "{{SSH_INDICATOR}}": INDICATOR if active == "ssh" else "",
    }
    for marker, value in replacements.items():
        template = template.replace(marker, value)
    if "{{" in template or "}}" in template:
        raise RuntimeError("公共导航模板包含未处理的占位符")
    return template


def render_page(active):
    template = PAGES[active].read_text(encoding="utf-8")
    count = template.count(PAGE_MARKER)
    if count != 1:
        raise RuntimeError(f"{PAGES[active].name} 必须恰好包含一个 {PAGE_MARKER}，实际为 {count} 个")
    return template.replace(PAGE_MARKER, render_navigation(active), 1)


# Replace only Grab's original homepage. APIs, bridge and lifespan remain unchanged.
app.router.routes[:] = [route for route in app.router.routes
                        if not (isinstance(route, Route) and route.path == "/")]


@app.get("/", include_in_schema=False)
def grab_panel():
    return HTMLResponse(render_page("grab"), headers={"Cache-Control": "no-cache"})


@app.get("/ssh", include_in_schema=False)
def ssh_panel():
    return HTMLResponse(render_page("ssh"), headers={"Cache-Control": "no-cache"})


# Legacy entry HTML and resource aliases must precede catch-all static mounts.
@app.get("/static/index.html", include_in_schema=False)
def legacy_grab_panel():
    return HTMLResponse(render_page("grab"), headers={"Cache-Control": "no-cache"})


@app.get("/static/style.css", include_in_schema=False)
def legacy_grab_style():
    return FileResponse(COMPAT / "grab-style.css")


@app.get("/static/panel.js", include_in_schema=False)
def legacy_grab_script():
    return FileResponse(FRONTEND / "grab" / "panel.js")


@app.get("/hub/ssh.html", include_in_schema=False)
def legacy_ssh_panel():
    return HTMLResponse(render_page("ssh"), headers={"Cache-Control": "no-cache"})


@app.get("/hub/hub.css", include_in_schema=False)
def legacy_ssh_style():
    return FileResponse(COMPAT / "ssh-hub.css")


@app.get("/hub/ssh.js", include_in_schema=False)
def legacy_ssh_script():
    return FileResponse(FRONTEND / "ssh" / "ssh.js")


@app.get("/hub/ssh-job.js", include_in_schema=False)
def legacy_ssh_job_script():
    return FileResponse(FRONTEND / "ssh" / "ssh-job.js")


@app.middleware("http")
async def hub_no_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/hub/", "/assets/")):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(ssh_router)
app.mount("/assets/shared", StaticFiles(directory=SHARED), name="shared-assets")
app.mount("/assets/grab", StaticFiles(directory=FRONTEND / "grab"), name="grab-assets")
app.mount("/assets/ssh", StaticFiles(directory=FRONTEND / "ssh"), name="ssh-assets")
app.mount("/static", StaticFiles(directory=FRONTEND / "grab"), name="legacy-static")
app.mount("/hub", StaticFiles(directory=COMPAT), name="legacy-hub")
