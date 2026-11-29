"""通过 Windows Shell 的 ITransferSource.RecycleItem 将文件移入系统回收站。"""
import ctypes
import os
from contextlib import ExitStack
from uuid import UUID

from .config import Failure


def recycle_files(paths):
    if os.name != "nt":
        raise Failure("此操作需要 Windows 系统回收站。")
    from _ctypes import COMError

    # COM 方法按 Windows SDK 中 IShellItem 和 ITransferSource 的接口顺序调用。
    ptr = ctypes.c_void_p
    out = ctypes.POINTER(ptr)
    bind = ctypes.WINFUNCTYPE(ctypes.HRESULT, ptr, ptr, ptr, out)(3, "BindToHandler")
    recycle = ctypes.WINFUNCTYPE(ctypes.HRESULT, ptr, ptr, ctypes.c_uint, out)(8, "RecycleItem")
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong)(2, "Release")
    shell = ctypes.OleDLL("shell32")
    com = ctypes.OleDLL("ole32")
    shell.SHGetKnownFolderItem.argtypes = (ptr, ctypes.c_uint, ptr, ptr, out)
    shell.SHCreateItemFromParsingName.argtypes = (ctypes.c_wchar_p, ptr, ptr, out)
    com.CoInitializeEx.argtypes = (ptr, ctypes.c_uint)
    uninitialize = ctypes.windll.ole32.CoUninitialize
    uninitialize.argtypes = ()
    uninitialize.restype = None
    iid_item = UUID("43826d1e-e718-42ee-bc55-a1e261c37bfe").bytes_le
    iid_transfer = UUID("00adb003-bde9-45c6-8e29-d09f9353e108").bytes_le
    bhid_transfer = UUID("d5e346a1-f753-4932-b403-4574800e2498").bytes_le
    bin_folder = UUID("b7534046-3ecb-4c18-be4e-64cd4cb7d6ac").bytes_le

    with ExitStack() as stack:
        com.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        stack.callback(uninitialize)

        def interface(method, *args):
            obj = ptr()
            try:
                method(*args, ctypes.byref(obj))
            except COMError as error:
                raise Failure(f"Windows Shell 回收操作失败（0x{error.hresult & 0xffffffff:08X}）。") from error
            if not obj:
                raise Failure("Windows 未返回回收站项目，请检查系统回收站。")
            stack.callback(release, obj)
            return obj

        destination = interface(shell.SHGetKnownFolderItem, bin_folder, 0, None, iid_item)
        parent = interface(shell.SHCreateItemFromParsingName, str(paths[0].parent), None, iid_item)
        transfer = interface(bind, parent, None, bhid_transfer, iid_transfer)
        for path in paths:
            item = interface(shell.SHCreateItemFromParsingName, str(path), None, iid_item)
            interface(recycle, transfer, item, destination, 0)
