# coding: utf-8
"""应用图标统一入口：主窗口、Windows 任务栏与系统托盘共用同一份 ICO。"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

from core.runtime_settings import ROOT_DIR


APP_USER_MODEL_ID = "CapsWriter.Offline.Manager"
ICON_PATH = ROOT_DIR / "assets" / "cw-voice.ico"

# Win32 窗口图标相关常量
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
SM_CXICON = 32
SM_CYICON = 33
SM_CXSMICON = 49
SM_CYSMICON = 50
DEFAULT_ICON_SIZE = 32
DEFAULT_SMALL_ICON_SIZE = 16


def _shell32() -> Any:
    return ctypes.windll.shell32


def _user32() -> Any:
    return ctypes.windll.user32


def _configure_icon_api(user32: Any) -> None:
    """为 64 位进程声明句柄类型，避免 HICON 被默认 c_int 截断。"""
    try:
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
    except (AttributeError, TypeError):
        # 测试替身等非 ctypes 函数没有 argtypes 属性，忽略即可。
        pass


def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """在创建任何窗口前设置进程 AppUserModelID，确保任务栏使用独立应用身份。"""
    if sys.platform != "win32" or not app_id:
        return False
    try:
        shell32 = _shell32()
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        return shell32.SetCurrentProcessExplicitAppUserModelID(app_id) == 0
    except (AttributeError, OSError, TypeError):
        return False


def apply_tk_icon(window: Any, icon_path: Path | str | None = None) -> bool:
    """给 Tk 主窗口设置 iconbitmap(default=...)，同时覆盖后续弹出的对话框。"""
    path = Path(icon_path) if icon_path is not None else ICON_PATH
    if not path.is_file():
        return False
    try:
        window.iconbitmap(default=str(path))
        return True
    except Exception:
        return False


def _window_hwnd(window: Any) -> int | None:
    """取得 Tk 顶层窗口的真实 Win32 HWND（winfo_id 返回的是内部子窗口）。"""
    try:
        hwnd = int(window.winfo_id())
    except Exception:
        return None
    if hwnd <= 0:
        return None
    try:
        parent = int(_user32().GetParent(hwnd) or 0)
    except Exception:
        parent = 0
    return parent or hwnd


def set_windows_taskbar_icon(
    window: Any = None,
    *,
    hwnd: int | None = None,
    icon_path: Path | str | None = None,
) -> bool:
    """向 Windows 任务栏发送大小图标（WM_SETICON），调用前应已设置 AppUserModelID。"""
    if sys.platform != "win32":
        return False
    path = Path(icon_path) if icon_path is not None else ICON_PATH
    if not path.is_file():
        return False
    resolved_hwnd = int(hwnd) if hwnd is not None else _window_hwnd(window)
    if not resolved_hwnd:
        return False
    try:
        user32 = _user32()
        _configure_icon_api(user32)
        big_cx = user32.GetSystemMetrics(SM_CXICON) or DEFAULT_ICON_SIZE
        big_cy = user32.GetSystemMetrics(SM_CYICON) or DEFAULT_ICON_SIZE
        small_cx = user32.GetSystemMetrics(SM_CXSMICON) or DEFAULT_SMALL_ICON_SIZE
        small_cy = user32.GetSystemMetrics(SM_CYSMICON) or DEFAULT_SMALL_ICON_SIZE
        big_icon = user32.LoadImageW(
            None, str(path), IMAGE_ICON, big_cx, big_cy, LR_LOADFROMFILE,
        )
        small_icon = user32.LoadImageW(
            None, str(path), IMAGE_ICON, small_cx, small_cy, LR_LOADFROMFILE,
        )
        if not big_icon or not small_icon:
            return False
        user32.SendMessageW(resolved_hwnd, WM_SETICON, ICON_BIG, big_icon)
        user32.SendMessageW(resolved_hwnd, WM_SETICON, ICON_SMALL, small_icon)
        return True
    except (AttributeError, OSError, TypeError):
        return False


def load_tray_image(icon_path: Path | str | None = None) -> Any | None:
    """从同一 ICO 读取 pystray 托盘图像；图标缺失或 Pillow 不可用时返回 None。"""
    path = Path(icon_path) if icon_path is not None else ICON_PATH
    if not path.is_file():
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        image = Image.open(path)
        try:
            return image.convert("RGBA").copy()
        finally:
            image.close()
    except (OSError, ValueError):
        return None
