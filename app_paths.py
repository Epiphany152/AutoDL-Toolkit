"""统一解析 AutoDL Toolkit 的用户数据目录。

默认把用户数据放在项目目录同级的 AutoDLToolkit-Data 中，使程序与数据分离，
且不把盘符写死在业务模块里。环境变量优先于默认值：

    AUTODL_TOOLKIT_DATA_DIR     统一数据根目录
    AUTODLGRAB_DATA             抢卡数据目录（显式覆盖根目录下的 grab）
    AUTODL_MANAGER_DATA_DIR     SSH 管理器数据目录（显式覆盖根目录下的 manager）
    AUTODL_TOOLKIT_LOG_DIR      日志目录（显式覆盖根目录下的 logs）
"""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_ROOT = PROJECT_ROOT.parent / "AutoDLToolkit-Data"


def _path_from(environ, name):
    value = (environ.get(name) or "").strip()
    return Path(value).expanduser() if value else None


def _absolute(path, base):
    path = path if path.is_absolute() else base / path
    return path.resolve()


def resolve(environ=None):
    """Return (DATA_ROOT, GRAB_DATA_DIR, MANAGER_DATA_DIR, LOG_DIR).

    Relative overrides resolve against the project directory so the result never
    depends on the current working directory.
    """
    environ = os.environ if environ is None else environ
    root = _absolute(_path_from(environ, "AUTODL_TOOLKIT_DATA_DIR") or DEFAULT_DATA_ROOT, PROJECT_ROOT)
    grab = _absolute(_path_from(environ, "AUTODLGRAB_DATA") or root / "grab", PROJECT_ROOT)
    manager = _absolute(_path_from(environ, "AUTODL_MANAGER_DATA_DIR") or root / "manager", PROJECT_ROOT)
    logs = _absolute(_path_from(environ, "AUTODL_TOOLKIT_LOG_DIR") or root / "logs", PROJECT_ROOT)
    return root, grab, manager, logs


DATA_ROOT, GRAB_DATA_DIR, MANAGER_DATA_DIR, LOG_DIR = resolve()
